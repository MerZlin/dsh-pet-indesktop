//! The production assembly of the loop's runtime hook points.
//!
//! `pet_loop::HookRegistry` is only useful to a product if something builds it for a
//! production turn and hands it to the runner. These cases start at `Harness::open` and drive
//! a real turn through `run_once`; none of them builds a registry by hand, so what is
//! asserted here is what a host would actually get.
//!
//! * a registration made on the harness reaches the turn it names (and only that session);
//! * a launch that states nothing holds an empty registry and its turn is the baseline one;
//! * the builtin step-ceiling guard can be switched on, decides the same ceiling the inline
//!   guard decides, and is visibly the thing that ran;
//! * a hook that errors or panics leaves the turn alone and is readable from both the audit
//!   log and the display lane a product watches.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{PermissionMode, ProviderRequest};
use pet_kernel::{AcceptOutcome, CancelToken, Identity};
use pet_loop::hooks::HookFuture;
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayUpdate, HookContext, HookDecision, HookError,
    HookPayload, HookPoint, HookPolicy, LoopHook, ScriptedBroker, SharedSteering, TurnControl,
    BUILTIN_STEP_CEILING, LOOP_POINTS,
};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::Backend;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-hooks-wiring-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// The display lane a product watches. `diagnostic` is the one call this test is about.
#[derive(Default)]
struct Recorder {
    diagnostics: Mutex<Vec<(String, String)>>,
    budget_pause: Mutex<Option<Duration>>,
}

impl Recorder {
    fn diagnostics(&self) -> Vec<(String, String)> {
        self.diagnostics.lock().expect("diagnostics lock").clone()
    }

    /// Makes the first post-reply running-budget diagnostic block synchronously, moving
    /// the real wall clock past a stated ceiling after the model reply has already landed.
    fn pause_after_reply(&self, delay: Duration) {
        *self.budget_pause.lock().expect("budget pause lock") = Some(delay);
    }
}

impl DisplaySink for Recorder {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, kind: &str, note: &str) {
        if kind == "budget" {
            let pause = self.budget_pause.lock().expect("budget pause lock").take();
            if let Some(delay) = pause {
                std::thread::sleep(delay);
            }
        }
        self.diagnostics
            .lock()
            .expect("diagnostics lock")
            .push((kind.to_string(), note.to_string()));
    }
    fn durable(&self, _event: &EventEnvelope) {}
}

enum Answer {
    Allow,
    Directive(&'static str),
    Fail(&'static str),
    Panic,
    /// Allows the first call, then returns a future that never resolves.
    PendingAfterFirst,
}

struct Probe {
    id: &'static str,
    policy: HookPolicy,
    points: &'static [HookPoint],
    calls: Arc<AtomicUsize>,
    answer: Answer,
}

impl LoopHook for Probe {
    fn id(&self) -> &str {
        self.id
    }

    fn policy(&self) -> HookPolicy {
        self.policy.clone()
    }

    fn points(&self) -> &'static [HookPoint] {
        self.points
    }

    fn handle<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
    ) -> HookFuture<'a> {
        let call = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
        if matches!(self.answer, Answer::PendingAfterFirst) {
            if call > 1 {
                return Box::pin(async {
                    std::future::pending::<Result<HookDecision, HookError>>().await
                });
            }
            return Box::pin(async { Ok(HookDecision::Allow) });
        }
        let decision = match &self.answer {
            Answer::Allow => Ok(HookDecision::Allow),
            Answer::Directive(line) => Ok(HookDecision::Rewrite(HookPayload {
                directive: Some((*line).to_string()),
                ..HookPayload::default()
            })),
            Answer::Fail(message) => Err(HookError::new(*message)),
            Answer::Panic => panic!("probe {} panicked on purpose", self.id),
            Answer::PendingAfterFirst => unreachable!(),
        };
        Box::pin(async move { decision })
    }
}

fn one_point(point: HookPoint) -> &'static [HookPoint] {
    match point {
        HookPoint::TurnStarting => &[HookPoint::TurnStarting],
        HookPoint::MessageAppending => &[HookPoint::MessageAppending],
        HookPoint::StepStarting => &[HookPoint::StepStarting],
        HookPoint::ToolBatchStarting => &[HookPoint::ToolBatchStarting],
        HookPoint::StepStopping => &[HookPoint::StepStopping],
        HookPoint::StepContinuing => &[HookPoint::StepContinuing],
        HookPoint::Validating => &[HookPoint::Validating],
        HookPoint::Permitting => &[HookPoint::Permitting],
        HookPoint::Starting => &[HookPoint::Starting],
        HookPoint::BeforeExecute => &[HookPoint::BeforeExecute],
        HookPoint::AfterExecute => &[HookPoint::AfterExecute],
        HookPoint::Observe => &[HookPoint::Observe],
    }
}

fn probe(
    id: &'static str,
    point: HookPoint,
    order: i64,
    answer: Answer,
    calls: Arc<AtomicUsize>,
) -> Arc<dyn LoopHook> {
    Arc::new(Probe {
        id,
        policy: HookPolicy {
            order,
            ..HookPolicy::default()
        },
        points: one_point(point),
        calls,
        answer,
    })
}

/// The configuration every case starts from: a permissive, unattended launch over a temp
/// workspace. Each case states only what it is about.
fn base_config(root: &Path) -> HarnessConfig {
    let mut config = HarnessConfig::new(root, root.join("workspace"));
    config.profile_id = "profile:hooks-wiring".to_string();
    config.loop_config.mode = PermissionMode::Yolo;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.policy.allowed_tools = vec!["fs.list".to_string()];
    config
}

struct Fixture {
    root: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
    identity: Identity,
    recorder: Arc<Recorder>,
}

impl Fixture {
    fn new(label: &str, script: Script, tweak: impl FnOnce(&mut HarnessConfig)) -> Fixture {
        let root = temp_root(label);
        let provider = Arc::new(ScriptedProvider::new(script));
        let mut config = base_config(&root);
        tweak(&mut config);
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:hooks");
        Fixture {
            root,
            provider,
            harness: Arc::new(harness),
            identity,
            recorder: Arc::new(Recorder::default()),
        }
    }

    fn session(&self) -> String {
        self.identity.session_id.clone()
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: self.recorder.clone(),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, text: &str) -> pet_loop::TurnReport {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:hooks-wiring",
                &json!({"text": text}),
                self.control(),
            )
            .await
            .expect("the turn runs")
    }

    fn categories(&self) -> Vec<Category> {
        self.events()
            .into_iter()
            .map(|(category, _)| category)
            .collect()
    }

    fn events(&self) -> Vec<(Category, serde_json::Value)> {
        self.harness
            .store()
            .read_all_events(&self.identity.session_id, &self.identity.branch_id)
            .expect("events")
            .into_iter()
            .map(|event| (event.category, event.payload))
            .collect()
    }

    fn audits(&self, kind: &str) -> Vec<serde_json::Value> {
        self.harness
            .store()
            .audit_log(100)
            .expect("audit log")
            .into_iter()
            .filter(|entry| entry.kind == kind)
            .map(|entry| entry.detail)
            .collect()
    }

    fn pause_after_reply(&self, delay: Duration) {
        self.recorder.pause_after_reply(delay);
    }

    fn budget_snapshot(&self) -> serde_json::Value {
        let events = self
            .harness
            .store()
            .read_all_events(&self.identity.session_id, &self.identity.branch_id)
            .expect("events");
        let terminal = events
            .iter()
            .rev()
            .find(|event| event.category == Category::TurnTerminal)
            .expect("a terminal event");
        let digest = terminal.payload["budgetSnapshotRef"]["digest"]
            .as_str()
            .expect("the budget terminal names its snapshot");
        let bytes = self
            .harness
            .store()
            .get_blob(digest)
            .expect("budget snapshot blob");
        serde_json::from_slice(&bytes).expect("budget snapshot JSON")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// A model that spends one round on a tool and then has nothing left to say by itself: with a
/// one-request budget the ceiling is reached before the second round starts.
fn busy_script() -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.list".to_string(),
            arguments: json!({"path": "."}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("我做到这里。"),
    ])
}

/// Whether `actual` is the left-truncated form of `expected`: an ellipsis followed by a
/// strictly shorter suffix of `expected` (what the environment line's cwd bound produces).
fn is_left_truncation(actual: &str, expected: &str) -> bool {
    let Some(tail) = actual.strip_prefix('…') else {
        return false;
    };
    !tail.is_empty() && tail.chars().count() < expected.chars().count() && expected.ends_with(tail)
}

/// The requests with each run's own workspace path masked.
///
/// Two harnesses cannot share a store, so parity has to be compared across two roots; the
/// root is the one thing the runs legitimately disagree on, and masking it keeps every other
/// byte of the request under comparison. The environment line bounds its cwd from the left,
/// so a long root can arrive as a truncated path that no longer contains the full root text.
/// The `cwd` field is normalized only after verifying that it is this run's workspace path or
/// exactly its left-truncated form; anything else fails the test. Every other field of the
/// line stays verbatim.
fn masked(mut requests: Vec<ProviderRequest>, root: &Path) -> Vec<ProviderRequest> {
    let raw = root.display().to_string();
    let slashed = raw.replace('\\', "/");
    let expected_cwd = pet_kernel::paths::display_path(&root.join("workspace"));
    for request in &mut requests {
        for message in &mut request.messages {
            let text = match message.text.strip_prefix("[environment] cwd=") {
                Some(after) => {
                    let (cwd, rest) = match after.split_once(" · ") {
                        Some((cwd, rest)) => (cwd, Some(rest)),
                        None => (after, None),
                    };
                    assert!(
                        cwd == expected_cwd || is_left_truncation(cwd, &expected_cwd),
                        "the environment line's cwd is neither this run's workspace nor its \
                         left-truncated form: got {cwd:?}, expected {expected_cwd:?}"
                    );
                    match rest {
                        Some(rest) => format!("[environment] cwd=<root>/workspace · {rest}"),
                        None => "[environment] cwd=<root>/workspace".to_string(),
                    }
                }
                None => message.text.clone(),
            };
            message.text = text.replace(&raw, "<root>").replace(&slashed, "<root>");
        }
    }
    requests
}

/// A recursive digest of the workspace tree (relative path + bytes), used to prove two
/// configurations left the same files behind.
fn workspace_digest(root: &Path) -> String {
    fn collect(base: &Path, dir: &Path, out: &mut Vec<(String, Vec<u8>)>) {
        let mut entries: Vec<_> = std::fs::read_dir(dir)
            .expect("workspace read_dir")
            .map(|entry| entry.expect("workspace entry"))
            .collect();
        entries.sort_by_key(|entry| entry.file_name());
        for entry in entries {
            let path = entry.path();
            if path.is_dir() {
                collect(base, &path, out);
            } else if path.is_file() {
                let relative = path
                    .strip_prefix(base)
                    .expect("inside workspace")
                    .to_string_lossy()
                    .replace('\\', "/");
                out.push((relative, std::fs::read(&path).expect("workspace file")));
            }
        }
    }
    let mut files = Vec::new();
    if root.is_dir() {
        collect(root, root, &mut files);
    }
    files.sort();
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for (name, bytes) in files {
        for byte in name
            .bytes()
            .chain(std::iter::once(0))
            .chain(bytes)
            .chain(std::iter::once(0xff))
        {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
        }
    }
    format!("{hash:016x}")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_hook_registered_on_the_harness_runs_in_a_real_turn() {
    let fixture = Fixture::new(
        "registers",
        Script::new(vec![ScriptedTurn::text("the answer")]),
        |_config| {},
    );
    let session = fixture.session();
    let calls = Arc::new(AtomicUsize::new(0));
    fixture
        .harness
        .hooks()
        .register(
            &session,
            probe(
                "probe.turn-start",
                HookPoint::TurnStarting,
                0,
                Answer::Directive("这是 hook 在回合开始时写下的一行。"),
                calls.clone(),
            ),
        )
        .expect("registration");
    assert_eq!(
        fixture.harness.hooks().registered(&session),
        vec!["probe.turn-start".to_string()],
        "the harness holds the registration for the session it names"
    );

    // A registration for another session must not reach this turn.
    let other_calls = Arc::new(AtomicUsize::new(0));
    fixture
        .harness
        .hooks()
        .register(
            "session:another-one",
            probe(
                "probe.other-session",
                HookPoint::TurnStarting,
                0,
                Answer::Allow,
                other_calls.clone(),
            ),
        )
        .expect("registration");

    let report = fixture.run("说点什么").await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "the hook the harness was told about ran at the turn's first point"
    );
    assert_eq!(
        other_calls.load(Ordering::SeqCst),
        0,
        "another session's registration is not consulted by this turn"
    );
    let request = fixture
        .provider
        .last_request()
        .expect("the provider was called");
    assert!(
        request
            .messages
            .iter()
            .any(|message| message.text.contains("这是 hook 在回合开始时写下的一行。")),
        "the directive the hook returned reached the request the model was asked: {:?}",
        request
            .messages
            .iter()
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_default_harness_registers_nothing_and_its_turn_is_the_baseline() {
    let fixture = Fixture::new(
        "default",
        Script::new(vec![ScriptedTurn::text("the answer")]),
        |_config| {},
    );
    let session = fixture.session();
    assert!(
        fixture.harness.hooks().registered(&session).is_empty(),
        "a launch that states nothing registers no hook"
    );
    for point in LOOP_POINTS {
        assert!(
            fixture.harness.hooks().is_empty_for(&session, *point),
            "the loop's fast path is taken at {}: no hook machinery is entered",
            point.as_str()
        );
    }

    let report = fixture.run("说点什么").await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        fixture.categories(),
        vec![
            Category::UserIntent,
            Category::ContextProjection,
            Category::ModelMessage,
            Category::Delivery,
            Category::TurnTerminal,
        ],
        "an empty registry adds no event of its own"
    );
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "no hook ran, so no hook fault could be recorded"
    );
    assert!(
        fixture.recorder.diagnostics().is_empty(),
        "the product lane stays silent when nothing went wrong: {:?}",
        fixture.recorder.diagnostics()
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn the_builtin_step_ceiling_ends_the_same_turn_the_inline_guard_ends() {
    let ceiling = 1;
    let inline = Fixture::new("ceiling-inline", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
    });
    let builtin = Fixture::new("ceiling-hook", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
        config.step_ceiling_hook = true;
    });

    let inline_calls = Arc::new(AtomicUsize::new(0));
    inline
        .harness
        .hooks()
        .register(
            &inline.session(),
            probe(
                "probe.watch-step",
                HookPoint::StepStarting,
                10,
                Answer::Allow,
                inline_calls.clone(),
            ),
        )
        .expect("registration");
    let builtin_calls = Arc::new(AtomicUsize::new(0));
    builtin
        .harness
        .hooks()
        .register(
            &builtin.session(),
            probe(
                "probe.watch-step",
                HookPoint::StepStarting,
                10,
                Answer::Allow,
                builtin_calls.clone(),
            ),
        )
        .expect("registration");
    let inline_report = inline.run("一直做下去").await;
    let builtin_report = builtin.run("一直做下去").await;

    // The builtin is installed for the session at the turn that needs it, ahead of the
    // probe this test registered; unstated, it is not registered at all.
    assert_eq!(
        builtin.harness.hooks().registered(&builtin.session()),
        vec![
            BUILTIN_STEP_CEILING.to_string(),
            "probe.watch-step".to_string()
        ],
        "the switch installs the builtin for the session, ahead of later hooks"
    );
    assert!(
        !inline
            .harness
            .hooks()
            .registered(&inline.session())
            .contains(&BUILTIN_STEP_CEILING.to_string()),
        "unstated, the builtin is not registered"
    );

    // The ceiling fires in both runs: the same terminal, reason codes, model-call total,
    // events and provider requests. The builtin decides the next StepStarting before the
    // reply's tool batch is dispatched, so no side effect differs from the inline run.
    assert_eq!(inline_report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(builtin_report.terminal_state, inline_report.terminal_state);
    assert_eq!(builtin_report.reason_codes, inline_report.reason_codes);
    assert!(
        inline_report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_user_limit"),
        "the inline guard's own budget code is what both runs end with: {:?}",
        inline_report.reason_codes
    );
    assert_eq!(builtin_report.model_calls, inline_report.model_calls);
    assert_eq!(builtin_report.rounds, inline_report.rounds);
    assert_eq!(inline_report.tool_executions, 0);
    assert_eq!(builtin_report.tool_executions, 0);
    assert_eq!(builtin.categories(), inline.categories());
    assert_eq!(
        masked(builtin.provider.requests(), &builtin.root),
        masked(inline.provider.requests(), &inline.root),
        "the two runs send the provider the same bytes once each run's own workspace path \
         is masked"
    );

    let blocks = builtin.audits("hook.blocked");
    assert_eq!(blocks.len(), 1, "the builtin block is audited: {blocks:?}");
    assert_eq!(blocks[0]["hookId"], BUILTIN_STEP_CEILING);
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert!(inline.audits("hook.blocked").is_empty());

    // The probe runs at the first StepStarting in both runs; in the builtin run the builtin
    // (order 0) blocks the next StepStarting before the probe (order 10) is reached.
    assert_eq!(
        inline_calls.load(Ordering::SeqCst),
        builtin_calls.load(Ordering::SeqCst),
        "the probe is neither replayed nor run for the blocked next step"
    );
    inline.cleanup();
    builtin.cleanup();
}

/// Normal `--max-requests N` where the Nth reply asks for a write tool: both the builtin
/// and the inline guard must stop before that tool is dispatched, leaving the same tool
/// count, workspace hash, modelCalls, terminal/reason and wrap-up. Only the builtin path
/// adds the `hook.blocked` audit.
#[tokio::test(flavor = "multi_thread")]
async fn the_builtin_blocks_before_the_ceiling_replys_write_tool_is_dispatched() {
    let ceiling = 2;
    let script = || {
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.list".to_string(),
                arguments: json!({"path": "."}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.txt", "content": "should not be written"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("我做到这里。"),
        ])
    };
    let allow_write = |config: &mut HarnessConfig| {
        config.policy.allowed_tools = vec!["fs.list".to_string(), "fs.write".to_string()];
    };
    let inline = Fixture::new("write-inline", script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
        allow_write(config);
    });
    let builtin = Fixture::new("write-builtin", script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
        config.step_ceiling_hook = true;
        allow_write(config);
    });

    let inline_report = inline.run("一直做下去").await;
    let builtin_report = builtin.run("一直做下去").await;

    // Same budget terminal and wrap-up (2 planner requests + 1 tools-withheld wrap-up).
    assert_eq!(inline_report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(builtin_report.terminal_state, inline_report.terminal_state);
    assert_eq!(builtin_report.reason_codes, inline_report.reason_codes);
    assert!(builtin_report
        .reason_codes
        .iter()
        .any(|code| code.code == "budget_user_limit"));
    assert_eq!(builtin_report.model_calls, inline_report.model_calls);
    assert_eq!(inline_report.model_calls, 3);
    assert_eq!(builtin_report.rounds, inline_report.rounds);
    assert_eq!(inline_report.rounds, 2);

    // Same side effects: the ceiling reply's write tool is not dispatched by either guard.
    assert_eq!(inline_report.tool_executions, 1);
    assert_eq!(
        builtin_report.tool_executions,
        inline_report.tool_executions
    );
    assert_eq!(
        inline.categories(),
        builtin.categories(),
        "both runs record the same events"
    );
    let inline_hash = workspace_digest(&inline.root.join("workspace"));
    let builtin_hash = workspace_digest(&builtin.root.join("workspace"));
    assert_eq!(builtin_hash, inline_hash);
    assert!(!inline.root.join("workspace").join("note.txt").exists());
    assert!(!builtin.root.join("workspace").join("note.txt").exists());
    assert_eq!(
        masked(builtin.provider.requests(), &builtin.root),
        masked(inline.provider.requests(), &inline.root),
        "the planner and wrap-up requests are identical once each root is masked"
    );

    // Only the builtin run carries the durable block fact naming the builtin guard.
    let blocks = builtin.audits("hook.blocked");
    assert_eq!(blocks.len(), 1, "one builtin block audit: {blocks:?}");
    assert_eq!(blocks[0]["hookId"], BUILTIN_STEP_CEILING);
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert_eq!(blocks[0]["sessionId"], builtin.session());
    assert_eq!(
        blocks[0]["reason"],
        "2 model requests used against a 2 request budget; the ceiling is spent before \
         another step starts"
    );
    assert!(inline.audits("hook.blocked").is_empty());

    inline.cleanup();
    builtin.cleanup();
}

/// A normal `--max-requests N` launch (`N >= 1`) reaches the ceiling after a model reply,
/// not before the first step: with the builtin installed, the reply's work is left to the
/// next `StepStarting`, where `builtin.step-ceiling` blocks and that decision is audited.
/// The inline launch (hook off) terminates at the same ceiling without any hook block.
#[tokio::test(flavor = "multi_thread")]
async fn the_builtin_step_ceiling_decides_a_normal_request_ceiling_and_is_audited() {
    let ceiling = 1;
    let inline = Fixture::new("normal-inline", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
    });
    let builtin = Fixture::new("normal-hook", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(ceiling);
        config.step_ceiling_hook = true;
    });

    let inline_report = inline.run("一直做下去").await;
    let builtin_report = builtin.run("一直做下去").await;

    // The budget terminal and wrap-up are the inline guard's own, unchanged.
    assert_eq!(inline_report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(builtin_report.terminal_state, inline_report.terminal_state);
    assert_eq!(builtin_report.reason_codes, inline_report.reason_codes);
    assert!(
        inline_report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_user_limit"),
        "the inline run ends on its own request-ceiling code: {:?}",
        inline_report.reason_codes
    );
    assert_eq!(builtin_report.model_calls, inline_report.model_calls);
    assert_eq!(
        inline_report.model_calls, 2,
        "1 work request plus 1 wrap-up"
    );

    // The builtin blocked the next StepStarting and wrote the audit fact naming itself.
    let blocks = builtin.audits("hook.blocked");
    assert_eq!(blocks.len(), 1, "one hook block audit: {blocks:?}");
    assert_eq!(blocks[0]["hookId"], BUILTIN_STEP_CEILING);
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert_eq!(blocks[0]["sessionId"], builtin.session());
    assert_eq!(
        blocks[0]["reason"],
        "1 model requests used against a 1 request budget; the ceiling is spent before \
         another step starts"
    );
    assert!(
        inline.audits("hook.blocked").is_empty(),
        "the inline guard writes no hook block audit: {:?}",
        inline.audits("hook.blocked")
    );
    assert!(inline.audits("hook.failed").is_empty());
    assert!(builtin.audits("hook.failed").is_empty());

    // Default (hook off) keeps its old timing: the ceiling stops the turn before the
    // first reply's tool batch executes and does not add a step round.
    assert_eq!(inline_report.tool_executions, 0);
    assert_eq!(inline_report.rounds, 1);
    assert_eq!(builtin_report.tool_executions, 0);
    assert_eq!(builtin_report.rounds, 1);
    assert_eq!(builtin.categories(), inline.categories());
    assert_eq!(
        masked(builtin.provider.requests(), &builtin.root),
        masked(inline.provider.requests(), &inline.root)
    );

    inline.cleanup();
    builtin.cleanup();
}

/// Normal reply, then the real clock crosses the stated wall-clock boundary while the
/// first reply's accounting runs — well after the provider answered normally and before
/// the post-reply budget check. Request ceiling and wall clock are therefore both spent.
/// Inline order is token → request → wall-clock, so both runs must report the request
/// terminal/snapshot and stop before the reply's write tool is dispatched; only builtin
/// adds its `hook.blocked` audit.
#[tokio::test(flavor = "multi_thread")]
async fn request_ceiling_wins_over_wall_clock_when_both_fire_after_a_normal_reply() {
    let wall_limit_ms = 1_000;
    let pause_after_reply = Duration::from_millis(1_300);
    let make_script = || {
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.txt", "content": "should not be written"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("我做到这里。"),
        ])
    };
    let configure = |config: &mut HarnessConfig| {
        config.loop_config.budget.max_model_requests = Some(1);
        config.loop_config.budget.max_wall_clock_ms = wall_limit_ms;
        config.loop_config.wall_clock_explicit = true;
        config.policy.allowed_tools = vec!["fs.list".to_string(), "fs.write".to_string()];
    };
    let inline = Fixture::new("dual-inline", make_script(), configure);
    let builtin = Fixture::new("dual-builtin", make_script(), |config| {
        configure(config);
        config.step_ceiling_hook = true;
    });
    inline.pause_after_reply(pause_after_reply);
    builtin.pause_after_reply(pause_after_reply);

    let inline_report = inline.run("一直做下去").await;
    let builtin_report = builtin.run("一直做下去").await;

    // The reply itself was a normal tool_use reply: no provider timeout or error.
    for fixture in [&inline, &builtin] {
        let events = fixture.events();
        let model_messages: Vec<_> = events
            .iter()
            .filter(|(category, _)| *category == Category::ModelMessage)
            .map(|(_, payload)| payload.clone())
            .collect();
        assert!(!model_messages.is_empty());
        assert_eq!(model_messages[0]["finishReason"], "tool_use");
        assert_eq!(fixture.provider.call_count(), 2, "planner + wrap-up");
    }

    // Inline precedence: request gate wins over the wall clock that also elapsed.
    for report in [&inline_report, &builtin_report] {
        assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
        assert_eq!(report.reason_codes, inline_report.reason_codes);
        assert_eq!(report.reason_codes[0].code, "budget_user_limit");
        assert!(report
            .reason_codes
            .iter()
            .all(|code| code.code != "budget_wall_clock"));
        assert_eq!(report.model_calls, 2);
        assert_eq!(report.rounds, 1);
        assert_eq!(report.tool_executions, 0);
    }

    // Same side effects and bytes: the write tool never ran and the workspace matches.
    assert_eq!(
        workspace_digest(&inline.root.join("workspace")),
        workspace_digest(&builtin.root.join("workspace"))
    );
    assert!(!inline.root.join("workspace").join("note.txt").exists());
    assert!(!builtin.root.join("workspace").join("note.txt").exists());
    assert_eq!(builtin.categories(), inline.categories());
    let strip_deadline = |mut request: ProviderRequest| {
        request.deadline_ms = None;
        request
    };
    let inline_requests: Vec<_> = masked(inline.provider.requests(), &inline.root)
        .into_iter()
        .map(strip_deadline)
        .collect();
    let builtin_requests: Vec<_> = masked(builtin.provider.requests(), &builtin.root)
        .into_iter()
        .map(strip_deadline)
        .collect();
    assert_eq!(inline_requests.len(), 2);
    assert_eq!(
        builtin_requests, inline_requests,
        "planner and wrap-up requests match apart from the wall-clock deadline value"
    );

    // Durable budget facts agree on the metered dimension, used and limit.
    let inline_snapshot = inline.budget_snapshot();
    let builtin_snapshot = builtin.budget_snapshot();
    let normalize = |snapshot: &serde_json::Value| {
        let measurement = &snapshot["budgetMeasurement"];
        let trigger = &measurement["trigger"];
        let measured = &measurement["measured"];
        let wall_used = measured["wallClock"]["usedMs"]
            .as_u64()
            .expect("wall used ms");
        assert!(
            wall_used >= wall_limit_ms,
            "the wall clock really elapsed: {wall_used}"
        );
        assert_eq!(measured["wallClock"]["budgetMs"], wall_limit_ms);
        json!({
            "triggerCode": trigger["code"],
            "triggerDimension": trigger["dimension"],
            "triggerLimit": trigger["limit"],
            "triggerObserved": trigger["observed"],
            "modelRequestsBudget": measured["modelRequests"]["budget"],
            "modelRequestsUsed": measured["modelRequests"]["used"],
            "tokens": measured["tokens"],
            "wallBudgetMs": measured["wallClock"]["budgetMs"],
        })
    };
    let inline_facts = normalize(&inline_snapshot);
    let builtin_facts = normalize(&builtin_snapshot);
    assert_eq!(builtin_facts, inline_facts);
    assert_eq!(builtin_facts["triggerCode"], "budget_user_limit");
    assert_eq!(builtin_facts["triggerDimension"], "model_requests");
    assert_eq!(builtin_facts["triggerLimit"], 1);
    assert_eq!(builtin_facts["triggerObserved"], 1);
    assert_eq!(builtin_facts["modelRequestsBudget"], 1);
    assert_eq!(builtin_facts["modelRequestsUsed"], 1);

    // The builtin ran through the registry before tool dispatch; only it audits the block.
    let blocks = builtin.audits("hook.blocked");
    assert_eq!(blocks.len(), 1, "one builtin block audit: {blocks:?}");
    assert_eq!(blocks[0]["hookId"], BUILTIN_STEP_CEILING);
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert_eq!(
        blocks[0]["reason"],
        "1 model requests used against a 1 request budget; the ceiling is spent before \
         another step starts"
    );
    assert!(inline.audits("hook.blocked").is_empty());

    inline.cleanup();
    builtin.cleanup();
}

/// A custom `StepStarting` hook ordered before the builtin (`order = -1`, no independent
/// timeout) allows the first step and then waits forever on the second. When the post-reply
/// request and wall-clock budgets are both spent, the special ceiling decision must still
/// finish promptly with the request-priority budget terminal: the custom hook is bounded by
/// the turn clock/cancel, its timeout does not turn into a wall-clock terminal, and the
/// builtin is never reached, so no `hook.blocked` audit may be forged for it.
#[tokio::test(flavor = "multi_thread")]
async fn a_pending_custom_step_hook_before_the_builtin_is_bounded_by_the_turn_clock() {
    let wall_limit_ms = 1_000;
    let pause_after_reply = Duration::from_millis(1_300);
    let make_script = || {
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.txt", "content": "should not be written"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("我做到这里。"),
        ])
    };
    let configure = |config: &mut HarnessConfig| {
        config.loop_config.budget.max_model_requests = Some(1);
        config.loop_config.budget.max_wall_clock_ms = wall_limit_ms;
        config.loop_config.wall_clock_explicit = true;
        config.policy.allowed_tools = vec!["fs.list".to_string(), "fs.write".to_string()];
    };
    let inline = Fixture::new("pending-inline", make_script(), configure);
    let builtin = Fixture::new("pending-builtin", make_script(), |config| {
        configure(config);
        config.step_ceiling_hook = true;
    });
    let inline_calls = Arc::new(AtomicUsize::new(0));
    let builtin_calls = Arc::new(AtomicUsize::new(0));
    for (fixture, calls) in [(&inline, &inline_calls), (&builtin, &builtin_calls)] {
        fixture
            .harness
            .hooks()
            .register(
                &fixture.session(),
                probe(
                    "probe.pending",
                    HookPoint::StepStarting,
                    -1,
                    Answer::PendingAfterFirst,
                    calls.clone(),
                ),
            )
            .expect("registration");
    }
    inline.pause_after_reply(pause_after_reply);
    builtin.pause_after_reply(pause_after_reply);

    let (inline_report, builtin_report) = tokio::time::timeout(Duration::from_secs(4), async {
        tokio::join!(inline.run("一直做下去"), builtin.run("一直做下去"))
    })
    .await
    .expect("the spent-clock decision must not wait forever on a pending custom hook");

    for report in [&inline_report, &builtin_report] {
        assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
        assert_eq!(report.reason_codes, inline_report.reason_codes);
        assert_eq!(report.reason_codes[0].code, "budget_user_limit");
        assert_eq!(report.model_calls, 2);
        assert_eq!(report.rounds, 1);
        assert_eq!(report.tool_executions, 0);
    }
    assert_eq!(inline_calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        builtin_calls.load(Ordering::SeqCst),
        2,
        "the custom hook was polled once at the spent boundary and then timed out"
    );
    assert_eq!(
        workspace_digest(&inline.root.join("workspace")),
        workspace_digest(&builtin.root.join("workspace"))
    );
    assert!(!inline.root.join("workspace").join("note.txt").exists());
    assert!(!builtin.root.join("workspace").join("note.txt").exists());
    assert_eq!(builtin.categories(), inline.categories());
    let strip_deadline = |mut request: ProviderRequest| {
        request.deadline_ms = None;
        request
    };
    let inline_requests: Vec<_> = masked(inline.provider.requests(), &inline.root)
        .into_iter()
        .map(strip_deadline)
        .collect();
    let builtin_requests: Vec<_> = masked(builtin.provider.requests(), &builtin.root)
        .into_iter()
        .map(strip_deadline)
        .collect();
    assert_eq!(inline_requests.len(), 2);
    assert_eq!(builtin_requests, inline_requests);
    assert!(
        builtin.audits("hook.blocked").is_empty(),
        "the builtin never ran, so no builtin block audit may be written: {:?}",
        builtin.audits("hook.blocked")
    );
    assert!(inline.audits("hook.blocked").is_empty());
    assert!(builtin.audits("hook.failed").is_empty());
    assert!(inline.audits("hook.failed").is_empty());

    inline.cleanup();
    builtin.cleanup();
}

/// The deferred gate is only the request ceiling: a token ceiling is still checked on the
/// model reply itself, before any next `StepStarting` hook runs.
#[tokio::test(flavor = "multi_thread")]
async fn a_token_ceiling_still_stops_the_reply_before_the_builtin_step_block() {
    let fixture = Fixture::new("normal-token", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(1);
        config.loop_config.budget.max_tokens = Some(1);
        config.step_ceiling_hook = true;
    });

    let report = fixture.run("一直做下去").await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_tokens"),
        "the token gate still fires on the reply: {:?}",
        report.reason_codes
    );
    assert!(
        fixture.audits("hook.blocked").is_empty(),
        "the token terminal is not the builtin step block: {:?}",
        fixture.audits("hook.blocked")
    );
    assert_eq!(report.tool_executions, 0);
    fixture.cleanup();
}

/// The wall clock is not deferred either: a reply that outlives the stated clock ends on
/// the budget's wall-clock terminal before the next `StepStarting` hook runs.
#[tokio::test(flavor = "multi_thread")]
async fn a_wall_clock_ceiling_still_stops_the_reply_before_the_builtin_step_block() {
    let mut delayed = ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.list".to_string(),
        arguments: json!({"path": "."}),
        delay_ms: Some(30),
    }]);
    delayed.delay_ms = Some(30);
    let script = Script::new(vec![delayed, ScriptedTurn::text("我做到这里。")]);
    let fixture = Fixture::new("normal-wall", script, |config| {
        config.loop_config.budget.max_model_requests = Some(1);
        config.loop_config.budget.max_wall_clock_ms = 1;
        config.loop_config.wall_clock_explicit = true;
        config.step_ceiling_hook = true;
    });

    let report = fixture.run("一直做下去").await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_wall_clock"),
        "the wall-clock gate still fires on the reply: {:?}",
        report.reason_codes
    );
    assert!(
        fixture.audits("hook.blocked").is_empty(),
        "the wall-clock terminal is not the builtin step block: {:?}",
        fixture.audits("hook.blocked")
    );
    assert_eq!(report.tool_executions, 0);
    fixture.cleanup();
}

/// The builtin really is the check that runs: a declared budget of zero requests is spent
/// before the first round, so `StepStarting` is reached with the ceiling already reached and
/// the builtin's block is what the loop answers to.
#[tokio::test(flavor = "multi_thread")]
async fn the_builtin_decides_a_zero_request_budget_exactly_like_the_inline_guard() {
    let inline = Fixture::new("zero-inline", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(0);
    });
    let builtin = Fixture::new("zero-hook", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(0);
        config.step_ceiling_hook = true;
    });

    let inline_calls = Arc::new(AtomicUsize::new(0));
    inline
        .harness
        .hooks()
        .register(
            &inline.session(),
            probe(
                "probe.watch-step",
                HookPoint::StepStarting,
                10,
                Answer::Allow,
                inline_calls.clone(),
            ),
        )
        .expect("registration");
    let builtin_calls = Arc::new(AtomicUsize::new(0));
    builtin
        .harness
        .hooks()
        .register(
            &builtin.session(),
            probe(
                "probe.watch-step",
                HookPoint::StepStarting,
                10,
                Answer::Allow,
                builtin_calls.clone(),
            ),
        )
        .expect("registration");

    let inline_report = inline.run("一直做下去").await;
    let builtin_report = builtin.run("一直做下去").await;

    assert_eq!(inline_report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(builtin_report.terminal_state, inline_report.terminal_state);
    assert_eq!(builtin_report.reason_codes, inline_report.reason_codes);
    assert_eq!(builtin.categories(), inline.categories());
    assert_eq!(inline_report.model_calls, 0);
    assert_eq!(builtin_report.model_calls, 0);
    assert_eq!(
        builtin.provider.call_count(),
        inline.provider.call_count(),
        "neither configuration asks the provider for anything"
    );

    // The inline run lets the later probe run and then the loop's own check stops the turn;
    // the hook run's builtin (order 0) blocks before the probe (order 10) is reached.
    assert_eq!(
        inline_calls.load(Ordering::SeqCst),
        1,
        "the inline run reaches StepStarting once, before its budget check"
    );
    assert_eq!(
        builtin_calls.load(Ordering::SeqCst),
        0,
        "the builtin's block is what the loop answered to: the later probe never ran"
    );
    inline.cleanup();
    builtin.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_faulting_hook_leaves_the_turn_alone_and_is_visible_to_the_product() {
    let fixture = Fixture::new(
        "faults",
        Script::new(vec![ScriptedTurn::text("the answer")]),
        |_config| {},
    );
    let session = fixture.session();
    let failing_calls = Arc::new(AtomicUsize::new(0));
    fixture
        .harness
        .hooks()
        .register(
            &session,
            probe(
                "probe.broken",
                HookPoint::TurnStarting,
                0,
                Answer::Fail("the workspace index is missing"),
                failing_calls.clone(),
            ),
        )
        .expect("registration");
    let panicking_calls = Arc::new(AtomicUsize::new(0));
    fixture
        .harness
        .hooks()
        .register(
            &session,
            probe(
                "probe.panics",
                HookPoint::StepStarting,
                0,
                Answer::Panic,
                panicking_calls.clone(),
            ),
        )
        .expect("registration");

    let report = fixture.run("说点什么").await;

    // The turn is the one it would have been: the default policy pauses the hook, it does
    // not close the point.
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "the answer");
    assert!(failing_calls.load(Ordering::SeqCst) > 0);
    assert!(
        panicking_calls.load(Ordering::SeqCst) > 0,
        "a panic is one fault, not the end of the turn"
    );

    // The durable record: one `hook.failed` per fault, naming the hook, the point and the
    // fault kind.
    let audits = fixture.audits("hook.failed");
    assert_eq!(audits.len(), 2, "one row per faulting hook: {audits:?}");
    let broken = audits
        .iter()
        .find(|row| row["hookId"] == "probe.broken")
        .expect("the error is named");
    assert_eq!(broken["point"], HookPoint::TurnStarting.as_str());
    assert_eq!(broken["fault"], "error");
    assert_eq!(broken["message"], "the workspace index is missing");
    assert_eq!(broken["onFailure"], "pause");
    assert_eq!(broken["sessionId"], session.as_str());
    let panicked = audits
        .iter()
        .find(|row| row["hookId"] == "probe.panics")
        .expect("the panic is named");
    assert_eq!(panicked["point"], HookPoint::StepStarting.as_str());
    assert_eq!(panicked["fault"], "panic");

    // The product lane: the same facts reach the display sink the caller watches, under the
    // existing `hook.failed` diagnostic kind (no new event category).
    let diagnostics = fixture.recorder.diagnostics();
    assert!(
        diagnostics
            .iter()
            .any(|(kind, note)| kind == "hook.failed" && note.contains("probe.broken")),
        "the product can read the error: {diagnostics:?}"
    );
    assert!(
        diagnostics
            .iter()
            .any(|(kind, note)| kind == "hook.failed" && note.contains("probe.panics")),
        "the product can read the panic: {diagnostics:?}"
    );
    fixture.cleanup();
}

/// The product's own entry point — `Backend::accept` + `Backend::start_turn` — builds its
/// runner in `harness::turn_lifecycle`, not through `run_once`. It reaches the same registry
/// (both parent paths build their runner in `budgeted_parent_runner`), so a hook registered
/// on the harness and the launch's builtin are live for a submitted turn too.
#[tokio::test(flavor = "multi_thread")]
async fn the_rpc_submission_path_consults_the_same_registry() {
    let fixture = Fixture::new(
        "rpc",
        Script::new(vec![ScriptedTurn::text("the answer")]),
        |config| {
            config.step_ceiling_hook = true;
        },
    );
    let session = fixture.session();
    let calls = Arc::new(AtomicUsize::new(0));
    fixture
        .harness
        .hooks()
        .register(
            &session,
            probe(
                "probe.rpc",
                HookPoint::TurnStarting,
                0,
                Answer::Allow,
                calls.clone(),
            ),
        )
        .expect("registration");

    let identity = fixture.harness.instance_identity();
    let payload = json!({"text": "说点什么"});
    let receipt = match fixture
        .harness
        .accept(&identity, "submission:hooks-rpc", &payload, None)
        .expect("the submission is accepted")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    fixture
        .harness
        .start_turn(&identity, &receipt, "submission:hooks-rpc", &payload)
        .expect("the turn starts")
        .expect("the harness names its turn");

    let deadline = Instant::now() + Duration::from_secs(60);
    while fixture
        .harness
        .running_turn(&session, &identity.branch_id)
        .is_some()
    {
        assert!(
            Instant::now() < deadline,
            "the submitted turn has not settled"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "the hook registered on the harness ran at the submitted turn's first point"
    );
    let mut registered = fixture.harness.hooks().registered(&session);
    registered.sort();
    assert_eq!(
        registered,
        vec![BUILTIN_STEP_CEILING.to_string(), "probe.rpc".to_string()],
        "the submitted turn installed the launch's builtin for its session"
    );
    assert_eq!(
        fixture.categories().last(),
        Some(&Category::TurnTerminal),
        "the turn reached its terminal"
    );
    fixture.cleanup();
}

/// A provider swap rebuilds the runner. The registry is the process's, not the runner's, so
/// the registration a host made before the swap is still the one the next turn consults.
#[tokio::test(flavor = "multi_thread")]
async fn a_provider_swap_keeps_the_registration() {
    let root = temp_root("swap");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the answer"),
    ])));
    let harness = Harness::open(base_config(&root)).expect("the harness opens");
    let session = harness.instance_identity().session_id;
    let calls = Arc::new(AtomicUsize::new(0));
    harness
        .hooks()
        .register(
            &session,
            probe(
                "probe.swap",
                HookPoint::TurnStarting,
                0,
                Answer::Allow,
                calls.clone(),
            ),
        )
        .expect("registration");

    let harness = harness.with_provider(provider);
    let identity = harness.instance_identity().with_turn("turn:swap");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(Recorder::default()),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = harness
        .run_once(
            identity,
            "submission:swap",
            &json!({"text": "说点什么"}),
            control,
        )
        .await
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "the rebuilt runner consults the registration made before the swap"
    );
    let _ = std::fs::remove_dir_all(&root);
}
