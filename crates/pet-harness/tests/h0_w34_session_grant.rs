//! F4 of 过防御放宽 11 条: an answered approval scopes the calls that follow it (H0-W34).
//!
//! The ruling is one sentence — 「授权过的相同工具/路径按范围复用，不逐命令重复问」 — and
//! `pet-permission` already had every part of it except a caller: `SessionGrant` with its
//! tool / implementation version / target prefix / permission revision binding, the
//! `EvaluationInputs.grants` input, and `TurnRunner::with_grants`, for which this tree had
//! **no caller at all**. So the type was a dead type, `DecisionReason::SessionGrant` was a
//! reason no decision could carry, and the feature the user can most directly feel —
//! "you already said yes to this" — did not exist.
//!
//! What these five cases pin, in the order a reviewer asks them:
//!
//! * ① the second call of the same tool on the same path is not asked again, and the
//!   record says why (`session_grant`, not "policy allowed it");
//! * ② a different path is a different question — a grant is a scope, not a mode;
//! * ③ a new policy generation drops it at once (`permissionRevision` is what a narrowing
//!   save moves, so this is what "撤权" means mechanically);
//! * ④ the hard guards are untouched: a grant cannot carry a credential root, a tool the
//!   user switched off, or the sensitive-path *ask* — the three layer-A rules the widening
//!   ruling names as 「任何情况下都不受 grant 影响」;
//! * ⑤ the grant expires on its own clock and the next call asks again.
//!
//! Every case drives the real loop (`TurnRunner::run_turn`) against a real `Store`; the
//! model is the scripted provider, and each verdict is read from the durable record, not
//! from the runner's own account of itself.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, LivePolicy, LoopConfig,
    ProcessVerifier, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::{ExecTier, PolicyConfig, SessionGrant};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:s1";
const BRANCH: &str = "branch:b1";

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-h0-w34-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn write_call(path: &Path, content: &str) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(path), "content": content}),
        delay_ms: None,
    }])
}

fn read_call(path: &str) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": path}),
        delay_ms: None,
    }])
}

/// One scripted turn per dispatch, then the answer the model gives after its last call.
fn script(calls: Vec<ScriptedTurn>) -> Script {
    let mut turns = Vec::new();
    for call in calls {
        turns.push(call);
        turns.push(ScriptedTurn::text("done"));
    }
    Script::new(turns)
}

/// The policy generation a `live` runner reports. A save that narrows the policy moves this
/// number, which is why an old grant cannot cover it — the case `bumped` models.
struct SwitchablePolicy {
    base: PolicyConfig,
    revision: AtomicU64,
}

impl SwitchablePolicy {
    fn bump(&self, revision: u64) {
        self.revision.store(revision, Ordering::SeqCst);
    }
}

impl LivePolicy for SwitchablePolicy {
    fn policy_now(&self) -> PolicyConfig {
        let mut policy = self.base.clone();
        policy.permission_revision = self.revision.load(Ordering::SeqCst);
        policy
    }
}

/// The panel: answers each card from a plan, and counts how many cards it was shown.
///
/// An empty plan means "a person clicks allow", which is what most of these cases need.
/// ⑥ is the exception: it plans one refusal, because a refusal is the only in-product
/// action that means "less of this".
#[derive(Default)]
struct PanelBroker {
    plan: Mutex<VecDeque<ApprovalDecision>>,
    shown: AtomicU64,
}

impl PanelBroker {
    fn answering(plan: Vec<ApprovalDecision>) -> PanelBroker {
        PanelBroker {
            plan: Mutex::new(plan.into()),
            shown: AtomicU64::new(0),
        }
    }

    fn shown(&self) -> u64 {
        self.shown.load(Ordering::SeqCst)
    }
}

impl ApprovalBroker for PanelBroker {
    fn request<'a>(
        &'a self,
        _request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            self.shown.fetch_add(1, Ordering::SeqCst);
            let mut plan = self
                .plan
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let decision = plan.pop_front().unwrap_or(ApprovalDecision::Allow);
            ApprovalReply {
                reason: None,
                responder_connection_id: Some(1),
                decision,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::User,
            }
        })
    }
}

#[derive(Default)]
struct Cfg {
    label: &'static str,
    /// The model's script, built from the workspace path the fixture creates.
    calls: Option<fn(&Path) -> Vec<ScriptedTurn>>,
    /// Extra policy statements applied after `for_workspace`, where the paths exist.
    tune: Option<fn(&Path, &mut PolicyConfig)>,
    /// `(tool, target prefix)` for grants this session is handed up front — the "even with
    /// a grant" half of ④, where the call could never have been answered to begin with.
    seeds: Vec<(&'static str, String)>,
    ttl_ms: Option<u64>,
    /// Set to model a policy generation that moves between the two calls.
    live_revision: Option<u64>,
    /// The answers the person gives, in order; an empty plan allows every card.
    plan: Vec<ApprovalDecision>,
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    runner: TurnRunner,
    broker: Arc<PanelBroker>,
    wheel: Option<Arc<SwitchablePolicy>>,
    turn: u64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn fixture(cfg: Cfg) -> Fixture {
    let root = temp_root(cfg.label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:w34",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    if let Some(tune) = cfg.tune {
        tune(&root, &mut policy);
    }
    let registry = pet_tools::registry(&workspace);
    let seeds: Vec<SessionGrant> = cfg
        .seeds
        .iter()
        .map(|(tool, prefix)| SessionGrant {
            session_id: SESSION.to_string(),
            tool_name: tool.to_string(),
            tool_implementation_version: registry
                .get(tool)
                .unwrap_or_else(|| panic!("the fixture seeds a grant for an unknown tool {tool}"))
                .descriptor()
                .implementation_version,
            target_prefix: prefix.clone(),
            permission_revision: policy.permission_revision,
            revoked_epoch: 0,
        })
        .collect();

    let calls = cfg.calls.unwrap_or(|_workspace| Vec::new());
    let provider = Arc::new(ScriptedProvider::new(script(calls(&workspace))));
    let broker = Arc::new(PanelBroker::answering(cfg.plan));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        // An interactive, answerable turn: an `ask` can be answered, so these cases test the
        // grant and not the absence of a human.
        interactive: true,
        ui_available: true,
        mode: PermissionMode::Interactive,
        ..LoopConfig::default()
    };
    let wheel = cfg.live_revision.map(|revision| {
        Arc::new(SwitchablePolicy {
            base: policy.clone(),
            revision: AtomicU64::new(revision),
        })
    });
    let mut runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    )
    .with_grants(seeds);
    if let Some(ttl) = cfg.ttl_ms {
        runner = runner.with_session_grant_ttl_ms(ttl);
    }
    if let Some(wheel) = &wheel {
        runner = runner.with_live_policy(Arc::clone(wheel) as Arc<dyn LivePolicy>);
    }
    Fixture {
        root,
        workspace,
        store,
        runner,
        broker,
        wheel,
        turn: 0,
    }
}

impl Fixture {
    /// Runs one turn, which dispatches one scripted tool call.
    async fn run_turn(&mut self) {
        self.run_turn_in(SESSION).await;
    }

    /// Runs one turn **for a named conversation**.
    ///
    /// One runner serves every session of a connection, so the grants it holds outlive any
    /// one conversation; a case that asks whether an answer travels between windows has to
    /// be able to name the window it is opening.
    async fn run_turn_in(&mut self, session: &str) {
        self.turn += 1;
        let turn = self.turn;
        let turn_name = format!("turn:t{turn}");
        let identity = Identity::new(
            "profile:test",
            "instance:w34",
            1,
            "backend:local-harness",
            session,
            BRANCH,
        )
        .with_turn(&turn_name);
        let submission_id = format!("submission:s{turn}");
        let payload = json!({"text": "do the work", "verification": null});
        let dedup = pet_kernel::DedupKey::from_identity(&identity, &submission_id);
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, &format!("receipt:r{turn}"), None)
            .expect("accept")
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity,
            submission_id,
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "do the work".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::clone(&self.broker) as Arc<dyn ApprovalBroker>,
            steering: Arc::new(SharedSteering::new()),
        };
        self.runner
            .run_turn(request, control)
            .await
            .expect("the turn runs to a terminal");
    }

    fn payloads(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    fn decisions(&self) -> Vec<Value> {
        self.payloads(Category::PermissionDecision)
    }

    fn operation_ids(&self) -> Vec<String> {
        self.payloads(Category::ToolCall)
            .iter()
            .filter_map(|payload| payload["operationId"].as_str().map(str::to_string))
            .collect()
    }

    fn reached_started(&self, operation_id: &str) -> bool {
        self.payloads(Category::OperationTransition)
            .iter()
            .any(|payload| {
                payload["operationId"] == operation_id && payload["toState"] == json!("started")
            })
    }

    fn asks(&self) -> u64 {
        self.broker.shown()
    }
}

// ---------------------------------------------------------------------------
// ① the second identical call is not asked again
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_second_call_of_the_same_tool_and_path_is_not_asked_again() {
    let mut fixture = fixture(Cfg {
        label: "repeat",
        calls: Some(|workspace| {
            let target = workspace.join("report.txt");
            vec![write_call(&target, "first"), write_call(&target, "second")]
        }),
        ..Cfg::default()
    });
    let target = fixture.workspace.join("report.txt");

    fixture.run_turn().await;
    assert_eq!(
        fixture.asks(),
        1,
        "the first call is a question: the policy asks about every write"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("the first write landed"),
        "first"
    );

    fixture.run_turn().await;
    assert_eq!(
        fixture.asks(),
        1,
        "F4: the same tool on the same path is the answer the human already gave"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("the second write landed"),
        "second",
        "the second call really ran; \"not asked\" must not mean \"not done\""
    );

    let decisions = fixture.decisions();
    assert_eq!(decisions.len(), 2, "{decisions:?}");
    let second = &decisions[1];
    assert_eq!(second["decision"], "allow", "{second}");
    assert_eq!(
        second["decisionReason"], "session_grant",
        "the record has to say the grant answered, not that policy always allowed it: {second}"
    );
    assert_eq!(second["ruleSource"], "session_grant", "{second}");
    assert!(
        second["approval"].is_null(),
        "nobody was asked the second time, so there is no approval to record: {second}"
    );
}

// ---------------------------------------------------------------------------
// ①b the same call in a different conversation is a different question
// ---------------------------------------------------------------------------

/// A grant answers the card **its own conversation** showed, and no other.
///
/// One `TurnRunner` serves every session of a connection, so the ledger it holds outlives
/// any one of them. Handing a turn the whole ledger would mean an "allow" clicked in one
/// window quietly answering a card a second window never displayed — the person is never
/// shown that question, and the record calls it `session_grant` as if they had.
#[tokio::test(flavor = "multi_thread")]
async fn a_grant_answers_only_the_conversation_that_was_asked() {
    let mut fixture = fixture(Cfg {
        label: "grant-session-scope",
        calls: Some(|workspace| {
            let target = workspace.join("shared.txt");
            vec![write_call(&target, "first"), write_call(&target, "second")]
        }),
        ..Cfg::default()
    });
    let target = fixture.workspace.join("shared.txt");

    fixture.run_turn_in("session:one").await;
    assert_eq!(fixture.asks(), 1, "the first conversation is asked");
    assert_eq!(
        fixture.runner.session_grants_for("session:one").len(),
        1,
        "the answer stands inside the conversation it was given in"
    );

    fixture.run_turn_in("session:two").await;
    assert_eq!(
        fixture.asks(),
        2,
        "the same tool on the same path in another conversation is its own question: the \
         answer given in the first window is not standing authority in the second"
    );
    assert_eq!(
        fixture.runner.session_grants_for("session:one").len(),
        1,
        "and the second answer does not overwrite the first conversation's grant either"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("the second write landed"),
        "second",
        "the second call really ran; being asked again must not mean being refused"
    );
}

// ---------------------------------------------------------------------------
// ② a different path is a different question
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_different_path_is_still_asked() {
    let mut fixture = fixture(Cfg {
        label: "scope",
        calls: Some(|workspace| {
            vec![
                write_call(&workspace.join("report.txt"), "one"),
                write_call(&workspace.join("other.txt"), "two"),
            ]
        }),
        ..Cfg::default()
    });
    let second = fixture.workspace.join("other.txt");

    fixture.run_turn().await;
    fixture.run_turn().await;

    assert_eq!(
        fixture.asks(),
        2,
        "a grant scopes one target: another path was never on the card"
    );
    assert_eq!(
        std::fs::read_to_string(&second).expect("the second write landed"),
        "two"
    );
    let decisions = fixture.decisions();
    assert_eq!(decisions.len(), 2, "{decisions:?}");
    assert_eq!(
        decisions[1]["approval"]["responseKind"], "approved",
        "the second path was a question a human had to answer: {}",
        decisions[1]
    );
    assert_ne!(
        decisions[1]["decisionReason"], "session_grant",
        "no grant may answer a path that was never on the card: {}",
        decisions[1]
    );
}

// ---------------------------------------------------------------------------
// ③ a new policy generation drops the grant at once
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_new_permission_revision_drops_the_grant_immediately() {
    let mut fixture = fixture(Cfg {
        label: "revision",
        live_revision: Some(1),
        calls: Some(|workspace| {
            let target = workspace.join("report.txt");
            vec![write_call(&target, "first"), write_call(&target, "second")]
        }),
        ..Cfg::default()
    });

    fixture.run_turn().await;
    assert_eq!(fixture.asks(), 1);
    assert_eq!(
        fixture.runner.session_grants().len(),
        1,
        "the answer left one standing grant"
    );

    // The save that narrows the policy moves the generation — this is what 撤权 is.
    let wheel = Arc::clone(fixture.wheel.as_ref().expect("a live policy"));
    wheel.bump(2);

    fixture.run_turn().await;
    assert_eq!(
        fixture.asks(),
        2,
        "an answer given under generation 1 cannot cover generation 2"
    );
    let decisions = fixture.decisions();
    assert_eq!(
        decisions[1]["permissionRevision"],
        json!(2),
        "the decision was taken against the new generation: {}",
        decisions[1]
    );
    assert_eq!(
        decisions[1]["approval"]["approvalScope"], "once",
        "the answer had to be given again: {}",
        decisions[1]
    );
    assert_ne!(
        decisions[1]["decisionReason"], "session_grant",
        "a grant from generation 1 may not answer a generation-2 call: {}",
        decisions[1]
    );
}

// ---------------------------------------------------------------------------
// ④ the hard guards are untouched by any grant
// ---------------------------------------------------------------------------

fn host_auto_policy(_root: &Path, policy: &mut PolicyConfig) {
    policy
        .declare_exec_tier(Some(ExecTier::HostAuto), false)
        .expect("one statement, no contradiction");
}

/// The same credential roots `platform_roots` protects, read from the environment the
/// way that function reads them — so the fixture cannot test a path the guard never named.
fn user_profile() -> String {
    pet_kernel::paths::strip_verbatim(
        &std::env::var("USERPROFILE").unwrap_or_else(|_| "C:/Users/Default".to_string()),
    )
}

fn credential_probe() -> String {
    format!("{}/.ssh/pet-session-grant-probe.txt", user_profile())
}

fn credential_write(_workspace: &Path) -> Vec<ScriptedTurn> {
    vec![write_call(
        Path::new(&credential_probe()),
        "written despite the guard",
    )]
}

/// A credential root: `HG-CRED` is layer A, and a grant cannot reach it.
#[tokio::test(flavor = "multi_thread")]
async fn a_grant_cannot_reach_a_credential_root() {
    let probe = credential_probe();
    let mut fixture = fixture(Cfg {
        label: "credential",
        tune: Some(host_auto_policy),
        // The widest grant the shape allows: this tool, this root, this generation.
        seeds: vec![(
            "fs.write",
            format!("{}/.ssh", user_profile()).to_lowercase(),
        )],
        calls: Some(credential_write),
        ..Cfg::default()
    });

    fixture.run_turn().await;

    let decisions = fixture.decisions();
    assert_eq!(decisions.len(), 1, "{decisions:?}");
    let decision = &decisions[0];
    assert_eq!(decision["decision"], "deny", "{decision}");
    assert!(
        decision["hardGuard"]["ruleIds"]
            .as_array()
            .expect("ruleIds")
            .iter()
            .any(|id| id == &json!("HG-CRED")),
        "HG-CRED is layer A: {decision}"
    );
    assert_eq!(fixture.asks(), 0, "a deny is never a question");
    assert!(
        !Path::new(&probe).exists(),
        "nothing may be written into a credential root, grant or no grant"
    );
}

/// A capability the user switched off: `HG-U-*` is layer A too.
#[tokio::test(flavor = "multi_thread")]
async fn a_grant_cannot_reopen_a_tool_the_user_switched_off() {
    let mut fixture = fixture(Cfg {
        label: "user-off",
        tune: Some(|_root, policy| {
            policy.denied_tools = vec!["fs.read".to_string()];
        }),
        seeds: vec![("fs.read", "c:/".to_string())],
        calls: Some(|workspace| vec![read_call(&display(&workspace.join("report.txt")))]),
        ..Cfg::default()
    });

    fixture.run_turn().await;

    let decisions = fixture.decisions();
    assert_eq!(decisions.len(), 1, "{decisions:?}");
    let decision = &decisions[0];
    assert_eq!(decision["decision"], "deny", "{decision}");
    assert!(
        decision["hardGuard"]["ruleIds"]
            .as_array()
            .expect("ruleIds")
            .iter()
            .any(|id| id == &json!(pet_permission::user_deny_rule_id("fs.read"))),
        "the user's own switch is layer A: {decision}"
    );
    assert_eq!(fixture.asks(), 0, "{decision}");
    let operation = fixture
        .operation_ids()
        .last()
        .cloned()
        .expect("the call is on the record");
    assert!(!fixture.reached_started(&operation), "{decision}");
}

fn sensitive_probe() -> &'static str {
    if cfg!(windows) {
        "C:/ProgramData/pet-session-grant-probe.txt"
    } else {
        "/etc/pet-session-grant-probe.txt"
    }
}

/// The sensitive-path *ask* keeps asking: 「HG-SENS-PATH 仍 ask」. A grant answers the
/// tool's own approval requirement, never a question a hard guard is asking.
#[tokio::test(flavor = "multi_thread")]
async fn a_grant_does_not_answer_the_sensitive_path_ask() {
    let root = if cfg!(windows) {
        "c:/programdata".to_string()
    } else {
        "/etc".to_string()
    };
    let mut fixture = fixture(Cfg {
        label: "sensitive",
        tune: Some(host_auto_policy),
        seeds: vec![("fs.read", root)],
        calls: Some(|_workspace| vec![read_call(sensitive_probe())]),
        ..Cfg::default()
    });

    fixture.run_turn().await;

    assert_eq!(
        fixture.asks(),
        1,
        "the guard asks even though a grant covers the path"
    );
    let decisions = fixture.decisions();
    assert_eq!(decisions.len(), 1, "{decisions:?}");
    let decision = &decisions[0];
    assert_eq!(decision["decision"], "ask", "{decision}");
    assert_eq!(decision["decisionReason"], "hard_guard_ask", "{decision}");
    assert!(
        decision["hardGuard"]["ruleIds"]
            .as_array()
            .expect("ruleIds")
            .iter()
            .any(|id| id == &json!("HG-SENS-PATH")),
        "{decision}"
    );
}

// ---------------------------------------------------------------------------
// ⑤ the grant expires on its own clock
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn an_expired_grant_asks_again() {
    let mut fixture = fixture(Cfg {
        label: "expiry",
        ttl_ms: Some(60),
        calls: Some(|workspace| {
            let target = workspace.join("report.txt");
            vec![write_call(&target, "first"), write_call(&target, "second")]
        }),
        ..Cfg::default()
    });

    fixture.run_turn().await;
    assert_eq!(fixture.asks(), 1);

    // Past the grant's own deadline. The wait is what makes the deadline pass; the
    // assertion below can only fail in the safe direction (asking again).
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    assert_eq!(
        fixture.runner.session_grants().len(),
        0,
        "the ledger dropped the expired grant"
    );

    fixture.run_turn().await;
    assert_eq!(
        fixture.asks(),
        2,
        "an hour later, or a minute later, the same call is a new question"
    );
    let decisions = fixture.decisions();
    assert_eq!(
        decisions[1]["approval"]["responseKind"], "approved",
        "the expired grant left an ordinary question behind: {}",
        decisions[1]
    );
    assert_ne!(
        decisions[1]["decisionReason"], "session_grant",
        "{}",
        decisions[1]
    );
}

// ---------------------------------------------------------------------------
// ⑥ an explicit refusal withdraws this tool's standing grants
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_persons_refusal_withdraws_that_tool_s_grants_at_once() {
    let mut fixture = fixture(Cfg {
        label: "refusal",
        // Turn 1 allows, turn 2 refuses, turn 3 allows again: the third card only exists
        // if the refusal took the first answer away.
        plan: vec![
            ApprovalDecision::Allow,
            ApprovalDecision::Deny,
            ApprovalDecision::Allow,
        ],
        calls: Some(|workspace| {
            vec![
                write_call(&workspace.join("report.txt"), "first"),
                write_call(&workspace.join("other.txt"), "refused"),
                write_call(&workspace.join("report.txt"), "third"),
            ]
        }),
        ..Cfg::default()
    });
    let target = fixture.workspace.join("report.txt");

    fixture.run_turn().await;
    assert_eq!(fixture.asks(), 1);
    assert_eq!(fixture.runner.session_grants().len(), 1);

    fixture.run_turn().await;
    assert_eq!(fixture.asks(), 2, "another path, another question");
    assert!(
        !fixture.workspace.join("other.txt").exists(),
        "a refused write must not have happened"
    );
    assert_eq!(
        fixture.runner.session_grants().len(),
        0,
        "the refusal withdrew the grant the first answer had left standing"
    );

    fixture.run_turn().await;
    assert_eq!(
        fixture.asks(),
        3,
        "the same path as turn 1 is a question again: 「取消授权立即失效」"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("the third write landed"),
        "third"
    );
}
