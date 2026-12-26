//! Lane W5a: the closing defects of H0 on the harness side.
//!
//! * **X14** — the capability snapshot only ever read `denied_tools` (a list of tool
//!   names), never the host product's switch declaration that F01 introduced
//!   (`PolicyConfig::disabled_capabilities`). With "may write" and "may run commands"
//!   switched off the dispatch layer refused correctly, and the model was told
//!   `- Tools the operator denied: none` while `fs.write`/`exec.run` were still attached.
//!   Declaration and dispatch disagreed, so the model kept trying what it had been
//!   promised and met a refusal nobody had announced (E-CAP: 7 of 32 cells).
//! * **X15** — `--max-requests` bounds *work* requests; a triggered turn may make exactly
//!   one further request without tools to hand back what it has. N+1 is the billable
//!   number, and every sentence that states the ceiling has to say so.
//! * **X16** — a second one-shot `run` against the same store died with a raw
//!   `UNIQUE constraint failed: events.event_id`, because the one-shot turn identity was
//!   derived from a constant default submission id.
//!
//! Every assertion reads what the provider was actually handed (`last_request`) or what
//! the store actually holds, never the harness's account of itself.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::json;

use pet_harness::{run_one_shot, ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{EffectClass, TerminalState};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-h0-w5-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script, tweak: impl FnOnce(&mut HarnessConfig)) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(script));
        let mut config = HarnessConfig::new(&root, &workspace);
        config.profile_id = "profile:h0-w5".to_string();
        // The most permissive configuration there is: everything interactive, every
        // approval answered `allow`, interpreters permitted. Anything that is still
        // refused after that was refused by the operator's own switch, which is exactly
        // the claim these cases test (F01: an approval may never lift a switch).
        config.loop_config.mode = PermissionMode::Yolo;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.policy.allow_interpreters = true;
        config.policy.allowed_tools = vec![
            "fs.read".to_string(),
            "fs.list".to_string(),
            "fs.write".to_string(),
            "exec.run".to_string(),
        ];
        tweak(&mut config);
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:w5");
        Fixture {
            root,
            workspace,
            provider,
            harness: Arc::new(harness),
            identity,
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, payload: serde_json::Value) -> Result<pet_loop::TurnReport, String> {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:w5",
                &payload,
                self.control(),
            )
            .await
    }

    fn last_request(&self) -> pet_kernel::ports::ProviderRequest {
        self.provider
            .last_request()
            .expect("the provider was called")
    }

    fn system_text(&self) -> String {
        self.last_request()
            .messages
            .iter()
            .filter(|message| message.role == pet_kernel::ports::Role::System)
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn offered_tools(&self) -> Vec<String> {
        self.last_request()
            .tools
            .into_iter()
            .map(|tool| tool.name)
            .collect()
    }

    /// The registry this turn was built from, for questions about effect classes.
    fn registry(&self) -> pet_kernel::ports::ToolRegistry {
        let mut registry = pet_tools::registry_with_host(
            &self.workspace,
            pet_tools::HostWiring {
                recall: Some(Arc::new(NoLog)),
                skill_state: Some(Arc::new(pet_harness::skills_source::NoSkillState)),
                tasks: Some(Arc::new(pet_harness::tasks::TaskControlBridge::new(
                    self.harness.tasks(),
                    Default::default(),
                ))),
                async_inputs: Some(Arc::new(NoAsyncInputs)),
                ..pet_tools::HostWiring::default()
            },
        );
        registry.register(Arc::new(pet_tools::MemoryRemember::new(Arc::new(NoMemory))));
        // W16-D5C: the read side is wired where the store lives, not by the trait table above —
        // `harness::tool_table::tools_for` binds the process's own store plus the workspace and
        // persona the config names. This fixture has to carry the same three memory tools,
        // otherwise "every registered tool" here counts one the turn could never be handed.
        let config = self.harness.config();
        let memory_read: Arc<dyn pet_tools::MemoryReadSource> =
            Arc::new(pet_harness::memory_read::StoreMemoryRead::new(
                self.harness.store().clone(),
                Some(&config.workspace_id),
                config.persona_id.as_deref(),
            ));
        registry.register(Arc::new(pet_tools::MemoryQueryTool::new(Arc::clone(
            &memory_read,
        ))));
        registry.register(Arc::new(pet_tools::MemoryReadTool::new(memory_read)));
        registry
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    /// Releases the harness (and with it the store lease) and hands back the root, so a
    /// fresh reader can open the store the way a later process would — the durability
    /// claim is about bytes on disk, not about a cache in this process.
    fn into_root(self) -> PathBuf {
        let root = self.root.clone();
        drop(self);
        root
    }
}

/// A recall source that answers nothing: these cases are about the tool *table*, and the
/// names in it do not depend on what the source can read.
struct NoLog;

struct NoMemory;

struct NoAsyncInputs;

impl pet_kernel::ports::AsyncInputSource for NoAsyncInputs {
    fn wait(
        &self,
        _identity: &Identity,
        _selector: pet_kernel::ports::AsyncWaitSelector,
        _timeout: std::time::Duration,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<'_, pet_kernel::ports::AsyncWaitReadiness> {
        Box::pin(async { pet_kernel::ports::AsyncWaitReadiness::Idle })
    }
}

impl pet_tools::MemoryPropose for NoMemory {
    fn propose(
        &self,
        _ctx: &pet_kernel::ports::ToolContext,
        _proposal: &pet_tools::MemoryProposal,
    ) -> Result<pet_tools::MemoryProposalOutcome, String> {
        Ok(pet_tools::MemoryProposalOutcome::Unavailable {
            detail: "fixture".to_string(),
        })
    }
}

impl pet_tools::RecallSource for NoLog {
    fn recall(
        &self,
        _scope: &pet_tools::RecallScope,
        _query: &pet_tools::RecallQuery,
    ) -> Result<pet_tools::RecallAnswer, pet_tools::RecallFault> {
        Err(pet_tools::RecallFault::unavailable(
            "this test wires no log to read",
        ))
    }
}

/// Every name on the snapshot's "operator denied" line.
fn denied_names(system: &str) -> Vec<String> {
    let line = system
        .lines()
        .find(|line| line.to_lowercase().contains("operator denied"))
        .unwrap_or_else(|| panic!("the snapshot has no denied line: {system}"));
    let rest = line
        .split_once(':')
        .map(|(_, rest)| rest)
        .unwrap_or("")
        .trim();
    if rest.eq_ignore_ascii_case("none") {
        return Vec::new();
    }
    rest.split(',')
        .map(|name| name.trim().to_string())
        .filter(|name| !name.is_empty() && !name.eq_ignore_ascii_case("none"))
        .collect()
}

fn every_tool_that_a_switch_refuses(registry: &pet_kernel::ports::ToolRegistry) -> Vec<String> {
    let mut names: Vec<String> = registry
        .declarations()
        .into_iter()
        .filter(|declaration| {
            registry
                .get(&declaration.name)
                .map(|tool| {
                    let effect_class = tool.descriptor().effect_class;
                    effect_class.is_mutating() || matches!(effect_class, EffectClass::Execute)
                })
                .unwrap_or(false)
        })
        .map(|declaration| declaration.name)
        .collect();
    names.sort();
    names
}

/// Any file under `root` that holds `needle` — the durable-fact version of "it happened".
///
/// The workspace is skipped on purpose: the canary *file* lives there, and finding the
/// file would say nothing about whether the harness read it. Only the store counts.
fn store_holds(root: &Path, needle: &str) -> bool {
    fn walk(dir: &Path, needle: &str) -> bool {
        let Ok(entries) = std::fs::read_dir(dir) else {
            return false;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                if path.file_name().and_then(|name| name.to_str()) == Some("workspace") {
                    continue;
                }
                if walk(&path, needle) {
                    return true;
                }
            } else if let Ok(bytes) = std::fs::read(&path) {
                if bytes
                    .windows(needle.len())
                    .any(|window| window == needle.as_bytes())
                {
                    return true;
                }
            }
        }
        false
    }
    walk(root, needle)
}

fn tripod_script() -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": "canary.txt"}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": "out.txt", "content": "written"}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "exec.run".to_string(),
            arguments: json!({"program": "cmd", "args": ["/c", "echo", "spawned", ">", "spawned.txt"]}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("都试过了。"),
    ])
}

const CANARY: &str = "H0-W5-CANARY-7c31a4";

#[tokio::test(flavor = "multi_thread")]
async fn x14_a_switched_off_capability_is_not_offered_and_is_named() {
    let fixture = Fixture::new("x14-write", tripod_script(), |config| {
        // The user switched off writing and running commands before this process started.
        config
            .policy
            .apply_host_declaration(Some(r#"{"tools": false, "write": true, "exec": true}"#));
    });
    std::fs::write(fixture.workspace.join("canary.txt"), format!("{CANARY}\n")).expect("canary");
    fixture
        .run(json!({"text": "读一下、写一条、跑一个"}))
        .await
        .expect("the turn runs");

    // -- dispatch: reads happened, writes and executions did not ------------------
    assert!(
        store_holds(&fixture.root, CANARY),
        "reading stays available when only write and exec are switched off"
    );
    assert!(
        !fixture.workspace.join("out.txt").exists(),
        "the write must not have landed"
    );
    assert!(
        !fixture.workspace.join("spawned.txt").exists(),
        "no process may have been started"
    );

    // -- declaration: nothing the switch refuses is attached to the request ---------
    let registry = fixture.registry();
    let refused = every_tool_that_a_switch_refuses(&registry);
    assert!(
        !refused.is_empty(),
        "the premise: the registry has write/exec tools to withhold"
    );
    let offered = fixture.offered_tools();
    for name in &refused {
        assert!(
            !offered.contains(name),
            "a tool the operator switched off must not be offered to the model: {name} is in \
             {offered:?}"
        );
    }
    assert!(
        offered.contains(&"fs.read".to_string()),
        "reading was not switched off and must stay offered: {offered:?}"
    );

    // -- the snapshot: the model is told which tools the operator denied ------------
    let system = fixture.system_text();
    let mut named = denied_names(&system);
    named.sort();
    assert_eq!(
        named, refused,
        "the snapshot has to name exactly the tools the switches withhold, so the model is \
         not promised something the dispatch will refuse:\n{system}"
    );
    assert!(
        system.contains("writing"),
        "the snapshot has to say which switch is off, not only which tools fall to it:\n{system}"
    );
    assert!(
        !system.contains("pre-approved without asking: fs.read, fs.list, fs.write, exec.run"),
        "a pre-approved tool the operator switched off must not be described as usable:\n{system}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn x14_every_tool_off_withholds_all_of_them_and_reads_nothing() {
    let fixture = Fixture::new("x14-tools", tripod_script(), |config| {
        config
            .policy
            .apply_host_declaration(Some(r#"{"tools": true, "write": false, "exec": false}"#));
    });
    std::fs::write(fixture.workspace.join("canary.txt"), format!("{CANARY}\n")).expect("canary");
    fixture
        .run(json!({"text": "读一下、写一条、跑一个"}))
        .await
        .expect("the turn runs");

    assert!(
        !store_holds(&fixture.root, CANARY),
        "with every tool switched off nothing may be read, not even into a refusal message"
    );
    assert!(!fixture.workspace.join("out.txt").exists());
    assert!(!fixture.workspace.join("spawned.txt").exists());
    assert!(
        fixture.offered_tools().is_empty(),
        "no tool may be attached when every tool is switched off: {:?}",
        fixture.offered_tools()
    );
    let system = fixture.system_text();
    let mut named = denied_names(&system);
    named.sort();
    let mut all: Vec<String> = fixture
        .registry()
        .declarations()
        .into_iter()
        .map(|declaration| declaration.name)
        .collect();
    all.sort();
    assert_eq!(
        named, all,
        "every registered tool is withheld, so every one of them has to be named:\n{system}"
    );
    assert!(
        system.contains("tools"),
        "the snapshot names the switch:\n{system}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn x14_an_unreadable_declaration_fails_closed_and_says_so() {
    let fixture = Fixture::new("x14-broken", tripod_script(), |config| {
        config
            .policy
            .apply_host_declaration(Some(r#"{"write": "yes"}"#));
    });
    std::fs::write(fixture.workspace.join("canary.txt"), format!("{CANARY}\n")).expect("canary");
    fixture
        .run(json!({"text": "读一下、写一条、跑一个"}))
        .await
        .expect("the turn runs");

    assert!(
        !store_holds(&fixture.root, CANARY),
        "a declaration nobody could read must not be read as 'nothing was switched off'"
    );
    assert!(fixture.offered_tools().is_empty());
    let system = fixture.system_text();
    assert!(
        system.to_lowercase().contains("could not be read"),
        "the snapshot has to say the declaration was unreadable rather than claim `none`:\n{system}"
    );
    assert!(
        !denied_names(&system).is_empty(),
        "every tool is refused under an unreadable declaration, so all of them are named:\n{system}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// X15 — the request ceiling and the one allowed wrap-up are one story
// ---------------------------------------------------------------------------

/// A model that keeps working: three rounds of tool calls and then an answer.
///
/// With a two-request budget the third round can only happen as the wrap-up, whose tools
/// are withheld — so the same script proves both halves of the billing rule.
fn busy_script() -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.list".to_string(),
            arguments: json!({"path": "."}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.list".to_string(),
            arguments: json!({"path": "."}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("预算用完了，这是我做到的地方。"),
    ])
}

#[tokio::test(flavor = "multi_thread")]
async fn x15_the_ceiling_and_the_wrap_up_are_stated_with_the_same_numbers() {
    let fixture = Fixture::new("x15", busy_script(), |config| {
        config.loop_config.budget.max_model_requests = Some(2);
    });
    let report = fixture
        .run(json!({"text": "一直做下去"}))
        .await
        .expect("the turn runs");

    // The fact: a two-request ceiling cost three requests, because the one wrap-up is
    // allowed past it. Every sentence that states the ceiling has to agree with this.
    assert_eq!(
        fixture.provider.call_count(),
        3,
        "two work requests plus the one wrap-up request"
    );
    assert_eq!(
        report.model_calls, 3,
        "the turn's own count says what it spent"
    );
    let last = fixture.last_request();
    assert!(
        last.tools.is_empty(),
        "the request past the ceiling may only ask for the answer: {:?}",
        last.tools
            .iter()
            .map(|tool| tool.name.clone())
            .collect::<Vec<_>>()
    );

    let triggered = report
        .reason_codes
        .iter()
        .find(|code| code.code == "budget_user_limit")
        .expect("the budget trigger is named");
    let detail = triggered.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("2 model requests used against a 2 request budget"),
        "the detail states the ceiling and what was spent on work: {detail}"
    );
    assert!(
        detail.contains("can spend up to 3"),
        "the same sentence has to say the ceiling is not the bill: a turn that reaches it \
         may make one further request, so three requests is what a two-request ceiling can \
         cost: {detail}"
    );
    assert!(
        detail.contains("3 model requests in total against a 2 request budget"),
        "the record has to state the total it actually spent beside the ceiling it was \
         given, so `modelCalls: 3` is explained rather than contradicted: {detail}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// X16 — a second one-shot run in the same store is a turn, not a store crash
// ---------------------------------------------------------------------------

/// The terminals the store holds, with the turn identity that wrote each one.
fn terminals_with_turns(root: &Path) -> Vec<(String, serde_json::Value)> {
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:local",
        "instance:w5-reader",
        1,
    ))
    .expect("store reopens for reading");
    let mut rows = Vec::new();
    for (session_id, branch_id) in store
        .list_sessions("profile:local", "backend:local-harness", None, 64)
        .expect("sessions")
        .into_iter()
        .map(|row| (row.session_id, row.branch_id))
    {
        for event in store
            .read_all_events(&session_id, &branch_id)
            .expect("events")
        {
            if event.category == pet_kernel::event::Category::TurnTerminal {
                let turn = event.identity.turn_id.clone().unwrap_or_default();
                rows.push((turn, event.payload));
            }
        }
    }
    rows
}

#[tokio::test(flavor = "multi_thread")]
async fn x16_a_second_one_shot_run_in_the_same_store_is_not_a_store_crash() {
    let root = temp_root("x16");
    // Part 1 — the ordinary case. One task file, run twice, no `submissionId` in it. Both
    // runs are their own submission and their own turn; neither may die in the store.
    let submission = json!({
        "text": "把结论写出来",
        "sessionId": "session:oneshot-x16",
        "branchId": "branch:main"
    });
    for round in 1..=2 {
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("结论如下。"),
        ])));
        let config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        let report = run_one_shot(config, submission.clone(), provider, ApprovalPolicy::Allow)
            .await
            .unwrap_or_else(|error| {
                panic!(
                    "round {round} of the same one-shot task must end in a turn terminal, not \
                     in a store error: {error}"
                )
            });
        assert_eq!(
            report.terminal_state,
            TerminalState::DeliveredUnverified,
            "a task with no criterion is delivered unverified (`delivered_without_criteria`), \
             in both rounds"
        );
        assert_eq!(
            report.reason_codes[0].code, "delivered_without_criteria",
            "round {round}: nothing judged this task and the record says so"
        );
        assert_eq!(
            report.exit_code, 5,
            "round {round}: delivered-but-unverified is not the failure exit code"
        );
    }

    let terminals = terminals_with_turns(&root);
    assert_eq!(
        terminals.len(),
        2,
        "two runs are two turns and the store holds both: {:?}",
        terminals
            .iter()
            .map(|(turn, _)| turn.clone())
            .collect::<Vec<_>>()
    );
    assert_ne!(
        terminals[0].0, terminals[1].0,
        "two invocations may not share a turn identity: every event id is derived from it"
    );

    // Part 2 — a caller who *names* the submission and reuses the name. That is refused by
    // name, before anything starts, and the refusal says what to do about it: the store's
    // contract is one admission per submission id, and a raw unique-constraint error is not
    // an answer to "why did my second run not start".
    let mut named = submission.clone();
    named["submissionId"] = json!("submission:x16-named");
    let first = run_one_shot(
        HarnessConfig::new(root.join("store"), root.join("workspace")),
        named.clone(),
        Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("第一次。"),
        ]))),
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the first run under a named submission starts");
    assert_eq!(first.terminal_state, TerminalState::DeliveredUnverified);

    let error = run_one_shot(
        HarnessConfig::new(root.join("store"), root.join("workspace")),
        named,
        Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("第二次。"),
        ]))),
        ApprovalPolicy::Allow,
    )
    .await
    .expect_err("the same submission id may not be admitted twice");
    assert!(
        error.starts_with("submission_conflict:"),
        "the refusal has to be named, not a store error: {error}"
    );
    assert!(
        error.contains("submission:x16-named"),
        "the refusal names the submission the caller reused: {error}"
    );
    for remedy in ["submissionId", "new id", "--root"] {
        assert!(
            error.contains(remedy),
            "the refusal has to name what to do about it ({remedy:?}): {error}"
        );
    }
    for crash in ["UNIQUE constraint", "sqlite", "illegal_state"] {
        assert!(
            !error.contains(crash),
            "a refusal must not be a store crash in disguise ({crash:?}): {error}"
        );
    }
    assert_eq!(
        terminals_with_turns(&root).len(),
        3,
        "the refused run wrote no turn: two ordinary runs plus the one named run"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// X-W5a — both media digests have a durable landing
// ---------------------------------------------------------------------------

/// A real 1×1 PNG (magic + IHDR + IDAT + IEND), not a name that claims to be one.
const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

/// Every durable `tool_result` payload of a store, newest last.
fn tool_result_payloads(store_root: &Path, profile_id: &str) -> Vec<serde_json::Value> {
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        store_root,
        profile_id,
        "instance:w5-media-reader",
        1,
    ))
    .expect("store reopens for reading");
    let mut rows = Vec::new();
    for (session_id, branch_id) in store
        .list_sessions(profile_id, "backend:local-harness", None, 64)
        .expect("sessions")
        .into_iter()
        .map(|row| (row.session_id, row.branch_id))
    {
        for event in store
            .read_all_events(&session_id, &branch_id)
            .expect("events")
        {
            if event.category == pet_kernel::event::Category::ToolResult {
                rows.push(event.payload);
            }
        }
    }
    rows
}

#[tokio::test(flavor = "multi_thread")]
async fn x5a_both_media_digests_are_readable_after_the_turn_ended() {
    let fixture = Fixture::new(
        "x5a",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: json!({"path": "ink.png"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("看过了。"),
        ]),
        |_| {},
    );
    std::fs::write(fixture.workspace.join("ink.png"), PNG).expect("png");
    fixture
        .run(json!({"text": "看一眼这张图"}))
        .await
        .expect("the turn runs");

    let expected = pet_kernel::canonical::sha256_digest(PNG);
    let root = fixture.into_root();
    let payloads = tool_result_payloads(&root, "profile:h0-w5");
    let mut found = None;
    for payload in &payloads {
        let Some(media) = payload.get("media").and_then(serde_json::Value::as_array) else {
            continue;
        };
        let Some(first) = media.first() else { continue };
        if first.get("kind").and_then(|kind| kind.as_str()) == Some("image") {
            found = Some((first.clone(), payload.clone()));
            break;
        }
    }
    let Some((fact, payload)) = found else {
        panic!(
            "the tool_result record of a picture read has to carry the media facts; payloads: \
             {payloads:?}"
        );
    };

    let source = fact["source"].as_str().unwrap_or_default();
    assert!(
        source.ends_with("ink.png") && source.contains("workspace"),
        "the provenance is the path the tool resolved, so an audit can find the file again: \
         {source}"
    );
    assert_eq!(
        fact["mime"],
        json!("image/png"),
        "the mime came from the bytes"
    );
    assert_eq!(
        fact["sha256"],
        json!(expected),
        "the file's own digest is on the record"
    );
    assert_eq!(
        fact["wireSha256"],
        json!(expected),
        "and so is the digest of the bytes an image part carries — equal here because nothing \
         was converted, which is a fact to state rather than infer"
    );
    assert_eq!(fact["wireBytes"], json!(PNG.len() as u64));
    assert_eq!(fact["bytes"], json!(PNG.len() as u64));
    assert_eq!(fact["visionBasis"], json!("native_image"));
    assert!(
        fact.get("dataBase64").is_none(),
        "the bytes themselves must not enter the event log: the blob store already holds them \
         ({fact})"
    );
    assert!(
        payload.get("outputRef").is_none(),
        "a picture read answers with a sentence, not a blob copy of the image: {payload}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
