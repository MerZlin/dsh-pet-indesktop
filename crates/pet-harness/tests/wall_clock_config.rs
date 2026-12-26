//! `budgets.maxWallClockSeconds` is the turn's wall clock, not a value a panel displays.
//!
//! The defect this covers: the settings document validated the key, put it in the runtime
//! snapshot, and no consumer ever read it. A user who saved a three-minute ceiling got the
//! build's 30-minute default, and a turn that should have been stopped kept spending.
//!
//! Every case here is a wiring case: it opens a real [`Harness`], saves the document through
//! [`ConfigService`] the way the panel does, and starts a real turn through
//! `Harness::run_once` / `Harness::run_goal`. Nothing in this file folds the document onto a
//! configuration itself — the two cases that expect the stored number to end a turn fail if
//! `lib.rs` stops calling `apply_stated_wall_clock`, which is what makes this a test of the
//! build and runner rather than of the helper.
//!
//! The precedence is one rule, not two: a ceiling stated for the turn itself — the launch's
//! `--max-wall-clock-ms` or a goal's own remaining bound — wins, and the document applies only
//! to a turn nobody stated one for. A build whose default is 30 minutes cannot fire in an
//! eight-second test, so a turn that does fire here fired on the stored number.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

/// The ceiling the settings document states, in the panel's spelling (seconds).
const STORED_SECONDS: i64 = 3;

/// How long the round after the work takes.
///
/// The margin is the fixture's premise, not a performance assertion: the **work** round has
/// to finish (its tool result committed) before the clock can fire, or the trigger would land
/// on the wrong round. A three-second ceiling leaves that round several times its measured
/// debug-build cost, and this round is far past whatever is left of it.
const SLOW_ROUND_MS: u64 = 8_000;

/// The goal whose continuation these cases run.
const GOAL_ID: &str = "goal:wall-clock";

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    harness: Arc<Harness>,
    identity: Identity,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        Fixture::with_launch(label, |_| {}, build)
    }

    /// Opens a harness in its own data root.
    ///
    /// `tweak` sees the configuration before the store is opened, so a case can state a launch
    /// fact — `--max-wall-clock-ms` above all — the same way the CLI does, with no second
    /// harness competing for the store's single writer.
    fn with_launch(
        label: &str,
        tweak: impl FnOnce(&mut HarnessConfig),
        build: impl FnOnce(&Path) -> Vec<ScriptedTurn>,
    ) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-wall-clock-config-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let provider = Arc::new(ScriptedProvider::new(Script::new(build(&workspace))));
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.profile_id = "profile:wall-clock".to_string();
        config.workspace_id = "workspace:wall-clock".to_string();
        // Goal acceptance spawns `verify-artifacts` from the harness's own executable. This
        // runs inside the test binary, which has no such subcommand, so name the built one.
        config.artifact_verifier_exe = Some(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")));
        // The default loop mode is non-interactive; a turn that writes a file needs the mode
        // in which the approval broker it was handed can allow the call.
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        tweak(&mut config);
        let harness = Arc::new(
            Harness::open(config)
                .expect("the harness opens")
                .with_provider(provider),
        );
        let identity = harness.instance_identity().with_turn("turn:t1");
        Fixture {
            root,
            workspace,
            harness,
            identity,
        }
    }

    /// Saves the execution document a panel would save.
    ///
    /// `None` writes a document that states no wall clock at all — the case where a turn must
    /// keep exactly the rule it had before this setting existed.
    fn save_document(&self, wall_clock_seconds: Option<i64>) {
        let mut document = json!({
            "workspace": {
                "workspaceId": self.harness.config().workspace_id.clone(),
                "canonicalPath": display(&self.workspace),
            },
            "execTier": "workspace",
            "approvalMode": "ask",
        });
        if let Some(seconds) = wall_clock_seconds {
            document["budgets"] = json!({"maxWallClockSeconds": seconds});
        }
        let reply = ConfigService::new(self.harness.store().clone())
            .patch(
                PatchRequest {
                    namespace: ConfigService::EXECUTION.to_string(),
                    expected_revision: None,
                    patch: document,
                    mutation_id: format!("mutation:wall-clock-{}", wall_clock_seconds.unwrap_or(0)),
                },
                &LiveState::idle(),
            )
            .expect("the panel's save lands");
        assert!(
            matches!(reply, PatchReply::Committed(_)),
            "the save commits: {reply:?}"
        );
    }

    /// Saves one active goal that is not already proven, so the next `run_goal` buys a turn.
    ///
    /// The acceptance is a required criterion only a person can attest and nobody has: the
    /// goal is uncovered, so it asks the model to work instead of settling before a turn.
    /// `max_active_ms` is the goal's own wall clock; `None` is a goal that states none, which
    /// is the case the settings document is allowed to bound.
    fn save_goal(&self, max_active_ms: Option<u64>) -> GoalRecord {
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "criteria": [{
                "id": "manual:review",
                "statement": "The user approves the finished report",
                "required": true,
                "kind": "manual",
                "evidence": {},
                "independence": "user_attested"
            }]
        }))
        .expect("acceptance");
        let goal = GoalRecord::create(
            GOAL_ID,
            "Keep improving the report until the user approves it",
            &self.harness.config().workspace_id,
            "config:wall-clock",
            acceptance,
            GoalBudget {
                // One work turn: a goal that kept buying turns on an uncovered criterion
                // would run past the script, and this case decides what the first turn runs
                // under.
                max_continuations: Some(1),
                max_work_requests: None,
                max_active_ms,
                ..GoalBudget::default()
            },
            true,
        )
        .expect("goal");
        GoalService::new(self.harness.store().clone())
            .save(goal.clone(), None, "mutation:create")
            .expect("save the goal");
        goal
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, text: &str) -> pet_loop::TurnReport {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:sub1",
                &json!({"text": text}),
                self.control(),
            )
            .await
            .expect("the turn runs")
    }

    /// The newest terminal on this fixture's branch.
    ///
    /// A goal continuation runs on the same session and branch as any other turn of this
    /// process, and each fixture runs exactly one turn, so "the newest terminal" is that
    /// turn's — without the test having to predict the goal turn's generated id.
    fn terminal(&self) -> Value {
        self.harness
            .store()
            .read_turn_terminal(&self.identity.session_id, &self.identity.branch_id, None)
            .expect("read the branch's terminal")
            .expect("the turn is settled")
            .payload
    }

    fn cleanup(self) {
        let Fixture { root, harness, .. } = self;
        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// One tool round that writes `note.txt`, with no delay: the work has to be on disk before the
/// clock is crossed, or the test is measuring the wrong moment.
fn work(workspace: &Path) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({
            "path": display(&workspace.join("note.txt")),
            "content": "the work that did happen",
        }),
        delay_ms: None,
    }])
}

/// A round that runs past the ceiling and says nothing the user can read: this is the round
/// the deadline cuts.
fn silence_after(delay_ms: u64) -> ScriptedTurn {
    let mut turn = ScriptedTurn::text("");
    turn.delay_ms = Some(delay_ms);
    turn
}

/// A round that answers after taking long enough to cross the stored ceiling.
fn slow_text_after(delay_ms: u64, text: &str) -> ScriptedTurn {
    let mut turn = ScriptedTurn::text(text);
    turn.delay_ms = Some(delay_ms);
    turn
}

/// The document is the ceiling: a turn nobody stated one for is stopped against the number the
/// panel saved, and the terminal names that number.
#[tokio::test(flavor = "multi_thread")]
async fn a_stored_wall_clock_stops_a_real_turn_and_names_its_own_number() {
    let fixture = Fixture::new("stored", |workspace| {
        vec![
            work(workspace),
            silence_after(SLOW_ROUND_MS),
            // The wrap-up a budget terminal is allowed: one request, no tools, and the
            // script has to answer it or the provider refuses the turn for another reason.
            ScriptedTurn::text(""),
        ]
    });
    fixture.save_document(Some(STORED_SECONDS));

    let report = fixture.run("write note.txt").await;

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "budget_wall_clock");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("3000 ms"),
        "the ceiling that fired is the one the document stated: {detail:?}"
    );
    assert_eq!(report.tool_executions, 1, "the work ran before the trigger");
    fixture.cleanup();
}

/// A turn the launch stated a ceiling for (`--max-wall-clock-ms`, 30 s here) keeps it: the
/// stored three seconds bound only turns nobody spoke for.
#[tokio::test(flavor = "multi_thread")]
async fn a_launch_statement_is_not_overruled_by_the_document() {
    let fixture = Fixture::with_launch(
        "launch",
        |config| {
            // What `--max-wall-clock-ms 30000` leaves on the launch's loop configuration.
            config.loop_config.budget.max_wall_clock_ms = 30_000;
            config.loop_config.wall_clock_explicit = true;
        },
        |workspace| vec![work(workspace), slow_text_after(SLOW_ROUND_MS, "done")],
    );
    fixture.save_document(Some(STORED_SECONDS));

    let report = fixture.run("write note.txt").await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the stored three seconds did not shorten a turn that stated thirty: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1);
    fixture.cleanup();
}

/// A store that states no wall clock leaves the turn exactly as it was: the same slow round
/// the document stopped above runs to its own answer here.
#[tokio::test(flavor = "multi_thread")]
async fn a_document_without_a_ceiling_changes_nothing() {
    let fixture = Fixture::new("unstated", |workspace| {
        vec![work(workspace), slow_text_after(SLOW_ROUND_MS, "done")]
    });
    fixture.save_document(None);

    let report = fixture.run("write note.txt").await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "no ceiling was stated, so none was invented: {:?}",
        report.reason_codes
    );
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code| code.code != "budget_wall_clock"),
        "the build default is a default, not a ceiling: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "done");
    fixture.cleanup();
}

/// A goal that states no wall clock of its own is bounded by the stored one, and the goal
/// turn's own terminal names the number it was stopped against.
#[tokio::test(flavor = "multi_thread")]
async fn a_stored_wall_clock_bounds_a_goal_that_did_not_state_one() {
    let fixture = Fixture::new("goal-stored", |_| {
        vec![
            slow_text_after(SLOW_ROUND_MS, "not yet"),
            // The wrap-up request a budget terminal buys.
            ScriptedTurn::text(""),
        ]
    });
    fixture.save_document(Some(STORED_SECONDS));
    fixture.save_goal(None);

    fixture
        .harness
        .run_goal(GOAL_ID, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal runs");

    let terminal = fixture.terminal();
    assert_eq!(
        terminal["reasonCodes"][0]["code"], "budget_wall_clock",
        "the goal turn was stopped by the clock: {terminal}"
    );
    let detail = terminal["reasonCodes"][0]["detail"]
        .as_str()
        .unwrap_or_default();
    assert!(
        detail.contains("3000 ms"),
        "the ceiling that fired is the document's: {detail:?}"
    );
    fixture.cleanup();
}

/// A goal that states its own wall clock keeps it: the same stored three seconds bound no part
/// of a goal turn that said thirty.
#[tokio::test(flavor = "multi_thread")]
async fn a_goal_statement_is_not_overruled_by_the_document() {
    let fixture = Fixture::new("goal-stated", |_| {
        vec![slow_text_after(SLOW_ROUND_MS, "not yet")]
    });
    fixture.save_document(Some(STORED_SECONDS));
    fixture.save_goal(Some(30_000));

    fixture
        .harness
        .run_goal(GOAL_ID, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal runs");

    let terminal = fixture.terminal();
    assert_eq!(
        terminal["terminalState"], "delivered_unverified",
        "the stored three seconds did not shorten a goal turn that stated thirty: {terminal}"
    );
    assert!(
        terminal["reasonCodes"]
            .as_array()
            .into_iter()
            .flatten()
            .all(|code| code["code"] != "budget_wall_clock"),
        "no clock fired: {terminal}"
    );
    fixture.cleanup();
}
