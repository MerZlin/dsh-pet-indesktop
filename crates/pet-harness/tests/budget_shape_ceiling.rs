//! A turn that goes in circles is stopped by the **shape** ceilings, and the snapshot it
//! leaves says which one, on what reading.
//!
//! `contracts/budget.md` §2 lists three dimensions that are not spend: the stall counter,
//! the repeat fingerprint and the per-class failure streak. They used to exist only as
//! prose — `budgetMeasurement.notMetered` named all three as "not tracked", which was true
//! and useless: a turn could re-read the same file until the token budget noticed nothing
//! had happened.
//!
//! What is pinned here (P0-1c):
//!
//! - the turn stops on the repeat fingerprint, and the terminal says so;
//! - `trigger.observed` equals the dimension's own reading in `measured`, so a reader can
//!   recompute the verdict instead of trusting the trigger text;
//! - the three shape dimensions are **no longer** listed in `notMetered` — a record that
//!   measures a dimension and also declares it unmetered is two contradictory claims;
//! - the snapshot still validates against the record branch of
//!   `contracts/turn-lifecycle.schema.json`.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::progress::ProgressLimits;
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayUpdate, LoopConfig, NullDisplay, ProcessVerifier,
    ScriptedBroker, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-budget-shape-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:budget-shape",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            identity: Identity::new(
                "profile:test",
                "instance:budget-shape",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(&self, checkpoints: bool) -> TurnRunner {
        self.runner_with_wall(checkpoints, false)
    }

    fn runner_with_wall(&self, checkpoints: bool, wall_clock_explicit: bool) -> TurnRunner {
        self.runner_with_progress(checkpoints, wall_clock_explicit, ProgressLimits::default())
    }

    fn runner_with_progress(
        &self,
        checkpoints: bool,
        wall_clock_explicit: bool,
        progress: ProgressLimits,
    ) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints: checkpoints,
            wall_clock_explicit,
            progress,
            ..LoopConfig::default()
        };
        // Neither spend ceiling may fire first: the dimension under test has to be the one
        // that stops this turn, or the assertions below would pass for the wrong reason.
        config.budget.max_tokens = None;
        config.budget.max_wall_clock_ms = 30 * 60 * 1000;
        config.budget.max_model_requests = Some(32);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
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
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn terminal(&self) -> Value {
        self.events()
            .into_iter()
            .find(|event| event.category == Category::TurnTerminal)
            .expect("a terminal event")
            .payload
    }

    fn blob(&self, reference: &Value) -> Value {
        let digest = reference
            .get("digest")
            .and_then(|value| value.as_str())
            .expect("a blob reference");
        let bytes = self.store.get_blob(digest).expect("blob reads back");
        serde_json::from_slice(&bytes).expect("blob is JSON")
    }
}

/// One read of the same file. Repeating it verbatim is the cheapest way to go in circles:
/// the arguments are identical and the file does not change, so the result is identical
/// too and the triple repeats.
fn read_again(file: &Path) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": display(file)}),
        delay_ms: None,
    }])
}

fn validate_budget_record(snapshot: &Value) {
    let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join("turn-lifecycle.schema.json");
    let text = std::fs::read_to_string(&path).expect("turn-lifecycle schema");
    let schema: Value = serde_json::from_str(&text).expect("schema parses");
    let validator = jsonschema::validator_for(&schema).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(snapshot)
        .map(|error| format!("{} at {}", error, error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "the budget snapshot must be a valid turn-lifecycle record:\n{}\nsnapshot: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(snapshot).unwrap_or_default()
    );
}

/// The first read carries text; twelve identical unchanged reads then hit the explicitly
/// configured doom-loop ceiling after the 3/5/8 warnings did not stop the turn.
#[tokio::test]
async fn the_repeat_hard_ceiling_stops_the_turn_and_the_snapshot_names_it() {
    let fixture = Fixture::new("repeat", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "the same answer, every time\n").expect("input file");
        let mut steps: Vec<ScriptedTurn> = (0..13).map(|_| read_again(&file)).collect();
        // The wrap-up request: one bounded finalization round, no tools.
        steps.push(ScriptedTurn::text(
            "the file says the same thing it said the first time",
        ));
        steps
    });

    let report = fixture
        .runner_with_progress(
            false,
            false,
            ProgressLimits {
                max_repeats: 12,
                max_stall_steps: 36,
                max_consecutive_failures: 12,
                ..ProgressLimits::default()
            },
        )
        .run_turn(
            fixture.request("read input.txt until it says something new"),
            fixture.control(),
        )
        .await
        .expect("the turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a turn going in circles is stopped by the shape ceiling, not finished"
    );

    let results: Vec<_> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    assert_eq!(
        results.len(),
        13,
        "one full read and twelve unchanged reads"
    );
    assert!(results[0]["outputRef"].is_object(), "{:?}", results[0]);
    for (index, result) in results.iter().enumerate().skip(1) {
        assert!(result["outputRef"].is_null(), "{result}");
        let summary = result["summary"].as_str().expect("short result summary");
        assert!(
            summary.contains("unchanged since the last read"),
            "{summary}"
        );
        assert!(
            summary.contains(&format!("read #{}", index + 1)),
            "{summary}"
        );
    }

    let terminal = fixture.terminal();
    let snapshot_ref = terminal
        .get("budgetSnapshotRef")
        .filter(|value| !value.is_null())
        .expect("a budget terminal states the snapshot it is about");
    let snapshot = fixture.blob(snapshot_ref);
    validate_budget_record(&snapshot);

    let measurement = &snapshot["budgetMeasurement"];
    assert_eq!(
        measurement["trigger"]["code"],
        json!("budget_repeat_fingerprint"),
        "the trigger code has to be the shape that fired: {measurement}"
    );
    assert_eq!(
        measurement["trigger"]["dimension"],
        json!("repeat_fingerprint"),
        "and the dimension has to be one of the six this build meters"
    );

    // The reading beside the ceiling: a reader recomputes the verdict instead of
    // believing the trigger text.
    let reading = &measurement["measured"]["repeatFingerprint"];
    assert_eq!(
        reading["maxRepeats"],
        json!(12),
        "twelve identical read-only triples is twelve repetitions: {reading}"
    );
    assert_eq!(reading["budget"], json!(12));
    assert_eq!(
        measurement["trigger"]["observed"], reading["maxRepeats"],
        "trigger.observed must equal the dimension's own reading (`contracts/budget.md` §8.1)"
    );

    // The stall counter is a *different* number: the first read produced progress, the
    // two that followed did not. Collapsing the two dimensions into one would make this
    // 3 as well.
    let progress = &measurement["measured"]["effectiveProgress"];
    assert_eq!(
        progress["stallSteps"],
        json!(11),
        "the first unchanged response opened a new triple (progress); the eleven after it did not: {progress}"
    );
    assert_eq!(progress["budget"], json!(36));
    assert!(
        measurement["trigger"]["detail"]
            .as_str()
            .unwrap_or_default()
            .contains("history:"),
        "the trigger detail keeps the warning/fingerprint history: {measurement}"
    );
    assert!(
        progress["lastProgressAt"].is_string(),
        "the first read was progress, so the turn has a timestamp for it: {progress}"
    );

    // Nothing failed, so the failure dimension reports a zero reading rather than being
    // absent — an absent dimension and a zero one are different claims.
    let failures = &measurement["measured"]["consecutiveFailures"];
    assert_eq!(failures["max"], json!(0));
    assert_eq!(failures["byClass"], json!([]));

    fixture.cleanup();
}

/// A dimension this build meters may not also be declared unmetered.
///
/// This is the honest half of the fix: the three shape dimensions were listed in
/// `notMetered` with reasons that read as "we do not look". They are looked at now, so the
/// list shrank. Leaving them in would let an auditor read a snapshot that measures a
/// dimension and denies measuring it in the same object.
#[tokio::test]
async fn checkpoint_routing_stays_bounded_by_the_request_ceiling() {
    let fixture = Fixture::new("checkpoint-long", |workspace| {
        let repeated = workspace.join("input.txt");
        std::fs::write(&repeated, "unchanged").expect("first file");
        let mut steps = vec![
            ScriptedTurn::text("The remaining files have not yet been checked."),
            ScriptedTurn::text(
                r#"{"status":"continue","reason":"files remain","next_step":"inspect the files"}"#,
            ),
        ];
        steps.extend((0..4).map(|_| read_again(&repeated)));
        steps.push(ScriptedTurn::text(
            r#"{"status":"continue","reason":"same bytes","next_step":"inspect the other files"}"#,
        ));
        for n in 0..40 {
            let path = workspace.join(format!("item-{n}.txt"));
            std::fs::write(&path, n.to_string()).expect("input");
            steps.push(read_again(&path));
        }
        steps.push(ScriptedTurn::text("Read all 40 remaining files."));
        steps.push(ScriptedTurn::text(
            r#"{"status":"done","reason":"all files checked"}"#,
        ));
        steps
    });
    let report = fixture
        .runner_with_progress(
            true,
            false,
            ProgressLimits {
                max_repeats: 3,
                repeat_warning_thresholds: Vec::new(),
                ..ProgressLimits::default()
            },
        )
        .run_turn(
            fixture.request("Inspect all the files in the workspace."),
            fixture.control(),
        )
        .await
        .expect("turn runs");
    let events = fixture.events();
    let results = events
        .iter()
        .filter(|e| e.category == Category::ToolResult)
        .count();
    let requests = fixture.provider.requests();
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "turn_checkpoints no longer disables the request ceiling: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.reason_codes[0].code, "budget_user_limit",
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        report.model_calls, 33,
        "32 work requests plus the single budget wrap-up"
    );
    assert_eq!(
        requests.len(),
        33,
        "the work ceiling is 32; only the one contracted no-tools wrap-up may exceed it"
    );
    assert!(
        requests[32].tools.is_empty(),
        "the only request past the work ceiling is the no-tools wrap-up"
    );
    assert_eq!(
        results, 28,
        "opening text, checkpoint decisions and the wrap-up do not execute tools"
    );
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::TurnTerminal)
            .count(),
        1
    );
    for index in [1, 6] {
        assert!(
            requests[index].tools.is_empty(),
            "checkpoint {index} must not execute tools"
        );
        assert!(requests[index]
            .messages
            .iter()
            .any(|message| message.text.contains("Checkpoint trigger:")));
    }
    assert!(requests[7]
        .messages
        .iter()
        .any(|message| message.text.contains("Next step: inspect the other files")));
    fixture.cleanup();
}

#[tokio::test]
async fn unchanged_work_after_a_recovery_checkpoint_stops_as_repetition() {
    let fixture = Fixture::new("repeat-after-checkpoint", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "unchanged").expect("file");
        let mut steps: Vec<_> = (0..4).map(|_| read_again(&file)).collect();
        steps.push(ScriptedTurn::text(
            r#"{"status":"continue","reason":"stuck","next_step":"read another file"}"#,
        ));
        steps.push(read_again(&file));
        steps.push(ScriptedTurn::text("The input never changed."));
        steps
    });
    let report = fixture
        .runner_with_progress(
            true,
            false,
            ProgressLimits {
                max_repeats: 3,
                repeat_warning_thresholds: Vec::new(),
                ..ProgressLimits::default()
            },
        )
        .run_turn(fixture.request("Read a changing input."), fixture.control())
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(fixture.provider.call_count(), 7);
    let terminal = fixture.terminal();
    assert_eq!(
        terminal["reasonCodes"][0]["code"],
        "budget_repeat_fingerprint"
    );
    assert!(terminal["reasonCodes"][0]["detail"]
        .as_str()
        .unwrap()
        .contains("stuck repeating work after the checkpoint"));
    fixture.cleanup();
}

#[tokio::test]
async fn the_dimensions_that_are_metered_are_not_also_declared_unmetered() {
    let fixture = Fixture::new("honest", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "one answer\n").expect("input file");
        vec![
            read_again(&file),
            read_again(&file),
            read_again(&file),
            read_again(&file),
            ScriptedTurn::text("done"),
        ]
    });

    fixture
        .runner_with_progress(
            false,
            false,
            ProgressLimits {
                max_repeats: 3,
                repeat_warning_thresholds: Vec::new(),
                ..ProgressLimits::default()
            },
        )
        .run_turn(fixture.request("read input.txt"), fixture.control())
        .await
        .expect("the turn runs");
    let terminal = fixture.terminal();
    let snapshot = fixture.blob(
        terminal
            .get("budgetSnapshotRef")
            .filter(|value| !value.is_null())
            .expect("a budget terminal states its snapshot"),
    );

    let not_metered: Vec<&str> = snapshot["budgetMeasurement"]["notMetered"]
        .as_array()
        .expect("notMetered is a list")
        .iter()
        .filter_map(|row| row.get("dimension").and_then(Value::as_str))
        .collect();
    for dimension in [
        "effective_progress",
        "repeat_fingerprint",
        "consecutive_failures",
    ] {
        assert!(
            !not_metered.contains(&dimension),
            "{dimension} is measured, so it cannot also be listed as unmetered: {not_metered:?}"
        );
    }
    // The three that genuinely are not metered stay named, each with its reason.
    for dimension in ["cost", "user_budget", "tool_resources"] {
        assert!(
            not_metered.contains(&dimension),
            "{dimension} is not metered and has to say so: {not_metered:?}"
        );
    }
    for row in snapshot["budgetMeasurement"]["notMetered"]
        .as_array()
        .expect("notMetered is a list")
    {
        let reason = row["reason"].as_str().unwrap_or_default();
        assert!(
            !reason.is_empty(),
            "an unmetered dimension without a reason is the same lie as a zero: {row}"
        );
    }

    fixture.cleanup();
}

/// The high-risk warning still lets a goal-mode stop checkpoint ask the model to converge.
#[tokio::test]
async fn a_high_risk_warning_asks_the_checkpoint_to_converge_without_stopping() {
    let fixture = Fixture::new("warn-checkpoint", |workspace| {
        let repeated = workspace.join("input.txt");
        let other = workspace.join("other.txt");
        std::fs::write(&repeated, "unchanged input\n").expect("input");
        std::fs::write(&other, "fresh evidence\n").expect("other");
        let mut steps: Vec<ScriptedTurn> = (0..4).map(|_| read_again(&repeated)).collect();
        steps.push(ScriptedTurn::text(
            r#"{"status":"continue","reason":"the same bytes keep coming back","next_step":"read other.txt"}"#,
        ));
        steps.push(read_again(&other));
        steps.push(ScriptedTurn::text(
            "read the other file after the checkpoint",
        ));
        steps.push(ScriptedTurn::text(
            r#"{"status":"done","reason":"checked both files"}"#,
        ));
        steps
    });
    let report = fixture
        .runner_with_progress(
            true,
            false,
            ProgressLimits {
                repeat_warning_thresholds: vec![3],
                ..ProgressLimits::default()
            },
        )
        .run_turn(fixture.request("Inspect the files."), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the checkpoint asked for convergence but did not stop the turn: {:?}",
        report.reason_codes
    );
    let requests = fixture.provider.requests();
    let checkpoint = requests
        .iter()
        .find(|request| {
            request.tools.is_empty()
                && request.messages.iter().any(|message| {
                    message
                        .text
                        .contains("Checkpoint trigger: progress warning")
                })
        })
        .expect("the high-risk warning asked the stop checkpoint");
    assert!(
        checkpoint.messages.iter().any(|message| message
            .text
            .contains("Repeated tool call warning: `fs.read` was called with the same arguments")),
        "the model saw the warning before the checkpoint asked it to converge"
    );
    assert!(
        requests.iter().any(|request| request
            .messages
            .iter()
            .any(|message| message.text.contains("Next step: read other.txt"))),
        "the checkpoint's next step reached the next request"
    );
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::ToolResult)
            .count(),
        5,
        "four repeated reads plus the other file"
    );
    fixture.cleanup();
}

#[derive(Default)]
struct Diagnostics(Mutex<Vec<(String, String)>>);

impl DisplaySink for Diagnostics {
    fn display(&self, _: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _: &Identity, kind: &str, note: &str) {
        self.0
            .lock()
            .expect("diagnostics")
            .push((kind.to_string(), note.to_string()));
    }
    fn durable(&self, _: &EventEnvelope) {}
}

/// Three / five / eight repeats of the same unchanged read warn the model and never stop
/// the turn; the model still finishes normally afterwards.
#[tokio::test]
async fn repeated_reads_warn_at_three_five_eight_without_stopping_the_turn() {
    let fixture = Fixture::new("warn-repeats", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "unchanged input\n").expect("input file");
        // The first unchanged response opens a new triple; reads 2..=9 are the repeat streak.
        let mut steps: Vec<ScriptedTurn> = (0..9).map(|_| read_again(&file)).collect();
        steps.push(ScriptedTurn::text("the input never changed"));
        steps
    });
    let display = Arc::new(Diagnostics::default());
    let report = fixture
        .runner(false)
        .run_turn(
            fixture.request("read input.txt"),
            TurnControl {
                display: display.clone(),
                ..fixture.control()
            },
        )
        .await
        .expect("the turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "warnings must not stop the turn: {:?}",
        report.reason_codes
    );
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::ToolResult)
            .count(),
        9,
        "all nine reads ran"
    );
    let warning_lines: Vec<String> = fixture
        .provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter())
        .filter(|message| message.text.contains("Repeated tool call warning"))
        .map(|message| message.text.clone())
        .collect();
    let joined = warning_lines.join("\n");
    for count in ["3 times", "5 times", "8 times"] {
        assert!(
            joined.contains(count),
            "the model sees the {count} warning: {warning_lines:?}"
        );
    }
    assert!(joined.contains("fs.read"), "{joined}");
    for line in &warning_lines {
        assert!(
            !line.contains("input.txt"),
            "the warning must not echo the raw arguments: {line}"
        );
    }
    let diagnostics = display.0.lock().expect("diagnostics").clone();
    let progress_warnings = diagnostics
        .iter()
        .filter(|(kind, note)| kind == "progress" && note.contains("Repeated tool call warning"))
        .count();
    assert_eq!(progress_warnings, 3, "{diagnostics:?}");
    fixture.cleanup();
}

/// Configured shape thresholds reach both the warning texts and the closing snapshot:
/// `trigger.limit` and each measured dimension's `budget` state the values actually used.
#[tokio::test]
async fn configured_progress_thresholds_are_used_in_warnings_and_the_snapshot() {
    let fixture = Fixture::new("configured", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "unchanged input\n").expect("input file");
        let mut steps: Vec<ScriptedTurn> = (0..6).map(|_| read_again(&file)).collect();
        steps.push(ScriptedTurn::text("the input never changed"));
        steps
    });
    let report = fixture
        .runner_with_progress(
            false,
            false,
            ProgressLimits {
                max_repeats: 5,
                cumulative_repeat_warning_thresholds: Vec::new(),
                repeat_warning_thresholds: vec![2, 4],
                max_stall_steps: 40,
                stall_warning_thresholds: vec![20],
                max_consecutive_failures: 15,
                failure_warning_thresholds: vec![5],
            },
        )
        .run_turn(
            fixture.request("read input.txt until it changes"),
            fixture.control(),
        )
        .await
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_repeat_fingerprint");
    let terminal = fixture.terminal();
    let snapshot = fixture.blob(
        terminal
            .get("budgetSnapshotRef")
            .filter(|value| !value.is_null())
            .expect("a shape stop names its snapshot"),
    );
    validate_budget_record(&snapshot);
    let measurement = &snapshot["budgetMeasurement"];
    assert_eq!(measurement["trigger"]["limit"], json!(5));
    assert_eq!(measurement["trigger"]["observed"], json!(5));
    assert_eq!(
        measurement["measured"]["repeatFingerprint"]["budget"],
        json!(5)
    );
    assert_eq!(
        measurement["measured"]["effectiveProgress"]["budget"],
        json!(40)
    );
    assert_eq!(
        measurement["measured"]["consecutiveFailures"]["budget"],
        json!(15)
    );
    let detail = measurement["trigger"]["detail"]
        .as_str()
        .unwrap_or_default();
    assert!(
        detail.contains("warnings [repeat:fs.read@2, repeat:fs.read@4]"),
        "the configured warning steps are the ones that fired: {detail}"
    );
    let warning_lines: Vec<String> = fixture
        .provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter())
        .filter(|message| message.text.contains("Repeated tool call warning"))
        .map(|message| message.text.clone())
        .collect();
    let joined = warning_lines.join("\n");
    assert!(
        joined.contains("2 times") && joined.contains("4 times"),
        "{joined}"
    );
    assert!(
        joined.contains("only after 5 consecutive repeats"),
        "the configured stop is stated in the warning: {joined}"
    );
    fixture.cleanup();
}

struct CancelOnToolResult {
    cancel: CancelToken,
    after: usize,
    seen: Mutex<usize>,
}

impl DisplaySink for CancelOnToolResult {
    fn display(&self, _: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::ToolResult {
            let mut seen = self.seen.lock().expect("seen");
            *seen += 1;
            if *seen == self.after {
                self.cancel
                    .cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
            }
        }
    }
}

/// A user Stop still wins immediately while the repeat guard is only warning.
#[tokio::test]
async fn a_user_stop_during_warned_repeats_still_ends_as_cancelled() {
    let fixture = Fixture::new("warn-cancel", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "unchanged input\n").expect("input file");
        let mut steps: Vec<ScriptedTurn> = (0..8).map(|_| read_again(&file)).collect();
        steps.push(ScriptedTurn::text("never reached"));
        steps
    });
    let cancel = CancelToken::new();
    let report = fixture
        .runner(false)
        .run_turn(
            fixture.request("read input.txt until stopped"),
            TurnControl {
                cancel: cancel.clone(),
                display: Arc::new(CancelOnToolResult {
                    cancel: cancel.clone(),
                    after: 3,
                    seen: Mutex::new(0),
                }),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("the turn settles");
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::ToolResult)
            .count(),
        3,
        "the fourth request never ran after Stop"
    );
    fixture.cleanup();
}

// Advance only between completed pieces of work, not while any request is in flight.
struct AdvanceAfterRead(tokio::sync::mpsc::UnboundedSender<()>);

impl pet_loop::DisplaySink for AdvanceAfterRead {
    fn display(&self, _: pet_loop::DisplayUpdate<'_>) {}
    fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::ToolResult {
            let _ = self.0.send(());
        }
    }
}

#[tokio::test(start_paused = true)]
async fn shape_wall_clock_crosses_the_default_boundary_unless_explicit() {
    use std::time::Duration;

    for explicit in [false, true] {
        let fixture = Fixture::new(&format!("virtual-wall-{explicit}"), |workspace| {
            let mut steps = Vec::new();
            for i in 0..3 {
                let file = workspace.join(format!("distinct-{i}.txt"));
                std::fs::write(&file, format!("distinct evidence {i}")).unwrap();
                let mut step = read_again(&file);
                step.delay_ms = Some(1);
                steps.push(step);
            }
            steps.push(ScriptedTurn::text("All three files were read."));
            steps.push(ScriptedTurn::text(
                r#"{"status":"done","reason":"all evidence checked"}"#,
            ));
            steps
        });
        let runner = fixture.runner_with_wall(true, explicit);
        let (send, mut receive) = tokio::sync::mpsc::unbounded_channel();
        let advance = tokio::spawn(async move {
            for _ in 0..2 {
                if receive.recv().await.is_some() {
                    tokio::time::advance(Duration::from_secs(15 * 60)).await;
                }
            }
        });
        let report = runner
            .run_turn(
                fixture.request("Read three distinct files."),
                TurnControl {
                    display: Arc::new(AdvanceAfterRead(send)),
                    ..fixture.control()
                },
            )
            .await
            .unwrap();
        advance.abort();
        assert_eq!(
            report.terminal_state,
            if explicit {
                TerminalState::BudgetExhausted
            } else {
                TerminalState::DeliveredUnverified
            },
            "{report:?}"
        );
        assert_eq!(
            fixture
                .events()
                .iter()
                .filter(|event| event.category == Category::ToolResult)
                .count(),
            if explicit { 2 } else { 3 }
        );
        if explicit {
            assert_eq!(
                fixture.terminal()["reasonCodes"][0]["code"],
                "budget_wall_clock"
            );
        }
        fixture.cleanup();
    }
}

/// The ordinary turn — no checkpoints, **no stated wall clock** — must keep going while it
/// makes progress. The 30-minute number in `BudgetConfig::default()` is the ceiling for an
/// explicit ask, not a total the user never stated.
#[tokio::test(start_paused = true)]
async fn an_unstated_wall_clock_does_not_stop_an_ordinary_turn_at_thirty_minutes() {
    use std::time::Duration;

    let fixture = Fixture::new("virtual-wall-ordinary", |workspace| {
        let mut steps = Vec::new();
        for i in 0..3 {
            let file = workspace.join(format!("distinct-{i}.txt"));
            std::fs::write(&file, format!("distinct evidence {i}")).unwrap();
            let mut step = read_again(&file);
            step.delay_ms = Some(1);
            steps.push(step);
        }
        steps.push(ScriptedTurn::text("All three files were read."));
        steps.push(ScriptedTurn::text(
            r#"{"status":"done","reason":"all evidence checked"}"#,
        ));
        steps
    });
    // No checkpoints and no explicit wall clock: this is the ordinary top-level turn.
    let runner = fixture.runner_with_wall(false, false);
    let (send, mut receive) = tokio::sync::mpsc::unbounded_channel();
    let advance = tokio::spawn(async move {
        for _ in 0..2 {
            if receive.recv().await.is_some() {
                tokio::time::advance(Duration::from_secs(15 * 60)).await;
            }
        }
    });
    let report = runner
        .run_turn(
            fixture.request("Read three distinct files."),
            TurnControl {
                display: Arc::new(AdvanceAfterRead(send)),
                ..fixture.control()
            },
        )
        .await
        .unwrap();
    advance.abort();
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "an unstated wall clock is not a 30-minute total: {report:?}"
    );
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::ToolResult)
            .count(),
        3,
        "every step ran; a default total would have stopped it after two"
    );
    let terminal = fixture.terminal();
    let codes: Vec<&str> = terminal["reasonCodes"]
        .as_array()
        .map(|rows| {
            rows.iter()
                .filter_map(|row| row.get("code").and_then(Value::as_str))
                .collect()
        })
        .unwrap_or_default();
    assert!(
        !codes.contains(&"budget_wall_clock"),
        "no wall-clock limit was stated, so none may be reported: {terminal}"
    );
    fixture.cleanup();
}
