//! The switch, the answer, and the restart: a skill switched off is still off afterwards.
//!
//! `skill.update` changes a durable fact, and it has two homes for it: the user's settings file
//! when the host declared one (`skills.stateFile`), and otherwise its own **answer** — the whole
//! canonical state, which the branch log records and the host folds back through [`SkillState`].
//! Both homes rest on the same promise: what is *stored* is every switch, not the part of it an
//! answer page had room to show.
//!
//! The answer used to be capped: `SKILL_UPDATE_ANSWER_BYTES` trimmed the rendering and reported
//! how many switches it had left out (`omittedDisabled`), so a store that read the answer back
//! lost exactly those. That form is retired (2026-12-03): the cap is `u64::MAX` now, the answer
//! carries `state.disabled` as the complete sorted, deduplicated set, `details.state` is that same
//! snapshot, and no answer counts what it omitted. Shortening the text delivery hands the model is
//! the delivery layer's business (`TOOL_DELIVERY_MAX_CHARS`), not the state's.
//!
//! The old defect lived in a branch the suite never entered — none of its 260 tests switched a
//! skill off, restarted, and read it back — so the cases below do exactly that, end to end:
//! switch off → drop every instance → construct new ones from the durable record alone → read the
//! skill and require the refusal.
//!
//! The fixture is deliberately far past one page (81 switches off, 79 of them 100-character
//! names), because a fixture that fits on a page cannot tell the two behaviours apart: a whole
//! snapshot and a trimmed rendering are the same bytes until the rendering has to be cut.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES;
use pet_kernel::CancelToken;
use pet_tools::skills::{
    FileSkillState, SkillList, SkillRead, SkillScope, SkillSource, SkillState, SkillStateFile,
    SkillUpdate, SkillsConfig, SkillsState,
};

/// Skills switched off before this turn starts — the earlier decisions of the same user.
///
/// Their names are long on purpose: 81 disabled names, 79 of them 100 characters, make the answer
/// 8 417 bytes — 8 174 of them `state.disabled` — so a producer that still trimmed to the
/// 6 000-byte page would have had to cut, and the store must not follow it.
const FILLERS: usize = 79;
const FILLER_PAD: usize = 90;

fn filler(index: usize) -> String {
    format!("skill-{index:03}-{}", "x".repeat(FILLER_PAD))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-skill-state-roundtrip-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime")
}

fn context(root: &Path) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:skillstate",
            "branch:roundtrip",
        )
        .with_turn("turn:skillstate")
        .with_operation("operation:skillstate"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn write_skill(root: &Path, name: &str, body: &str) {
    let dir = root.join(name);
    std::fs::create_dir_all(&dir).expect("skill dir");
    std::fs::write(
        dir.join("SKILL.md"),
        format!("---\nname: {name}\ndescription: what {name} is for\n---\n{body}\n"),
    )
    .expect("skill file");
}

fn run(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    root: &Path,
    arguments: Value,
) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root);
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))
}

/// The skills directory as a user's installation looks: three readable skills by name, plus the
/// fillers whose switches are what a page used to eat.
struct Fixture {
    root: PathBuf,
    config: SkillsConfig,
    /// Switched off before this turn: the state every restart has to keep.
    already_off: Vec<String>,
}

fn fixture(label: &str) -> Fixture {
    let root = temp_root(label);
    let skills = root.join("user");
    // `aaa-first` sorts first and `zzz-last` sorts last: whichever end a trimmed list lost, one of
    // them is in the group the cut reached.
    write_skill(&skills, "aaa-first", "the body of the first skill");
    write_skill(
        &skills,
        "mmm-live",
        "the body of a skill nobody switched off",
    );
    write_skill(&skills, "zzz-last", "the body of the last skill");
    let mut already_off = vec!["aaa-first".to_string()];
    for index in 0..FILLERS {
        let name = filler(index);
        write_skill(&skills, &name, "a filler body");
        already_off.push(name);
    }
    already_off.sort();
    let config = SkillsConfig::for_workspace(&root).with_source_root(SkillSource::User, skills);
    Fixture {
        root,
        config,
        already_off,
    }
}

impl Fixture {
    /// The switches the turn under test produces: the ones already off, plus `zzz-last`.
    fn expected_after_the_turn(&self) -> Vec<String> {
        let mut expected = self.already_off.clone();
        expected.push("zzz-last".to_string());
        expected.sort();
        expected
    }
}

/// The host's fold over the recorded answer, with a real file as its durable copy.
///
/// `pet_harness::skills_source::StoreSkillState` is the production fold: it reads the body the
/// last `skill.update` left in the branch — an answer carries its snapshot under `state` — and
/// re-reads its `disabled` list on every call. This type performs the same fold against a file, so
/// the test can drop every in-process object between the switch and the read: the bytes on disk are
/// the only thing that carries the decision.
struct RecordedSkillState {
    path: PathBuf,
}

impl SkillState for RecordedSkillState {
    fn state(&self, _scope: &SkillScope) -> Result<SkillsState, String> {
        let text = std::fs::read_to_string(&self.path)
            .map_err(|error| format!("{} could not be read: {error}", self.path.display()))?;
        let value: Value = serde_json::from_str(&text).map_err(|error| {
            format!(
                "{} is not the JSON this build writes ({error})",
                self.path.display()
            )
        })?;
        let snapshot = match value.get("state") {
            Some(state) => state,
            None => {
                // A body that carries only a rendering — the retired `omittedDisabled` count, or
                // its note — is a partial list, and a partial list read as the whole decision is
                // the defect this file pins.
                if value.get("omittedDisabled").is_some() || value.get("note").is_some() {
                    return Err(format!(
                        "{} holds a partial disable list, not the snapshot an answer records",
                        self.path.display()
                    ));
                }
                &value
            }
        };
        let disabled = snapshot
            .get("disabled")
            .and_then(Value::as_array)
            .ok_or_else(|| format!("{} has no `disabled` array", self.path.display()))?
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect::<Vec<String>>();
        Ok(SkillsState {
            disabled,
            source: format!("recorded state {}", self.path.display()),
            scanned_events: 1,
            scan_truncated: false,
        })
    }
}

fn recorded(path: &Path) -> Arc<dyn SkillState> {
    Arc::new(RecordedSkillState {
        path: path.to_path_buf(),
    })
}

fn record(path: &Path, state: &Value) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).expect("record directory");
    }
    std::fs::write(path, serde_json::to_vec_pretty(state).expect("json"))
        .expect("write the record");
}

/// The answer's own claim, checked against the switches this turn records.
///
/// The contract: the answer is compact JSON carrying `change`, `counts`, `note`, and
/// `state.disabled` as the complete sorted, deduplicated set — never a count of what did not fit,
/// because a state cut for a page is a switch lost at the next start. `details.state` is that same
/// snapshot.
///
/// Returns the parsed body, which is byte for byte what the branch log keeps: the log-family case
/// below reopens from exactly these bytes, so a snapshot that only lives in `details` cannot pass.
fn assert_answer_carries_every_switch(
    execution: &pet_kernel::ports::ToolExecution,
    expected: &[String],
    name: &str,
    enabled: bool,
) -> Value {
    let body = execution
        .output
        .as_deref()
        .expect("the answer carries bytes");
    // Measured on this fixture: 8 417 bytes, past the page on purpose. The floor is that
    // measurement, not a round guess: a fixture that quietly shrank — fewer fillers, a shorter pad
    // — fails here instead of turning "the state was too big to trim" into a case that proves
    // nothing.
    const MEASURED_ANSWER_BYTES: usize = 8_417;
    assert!(
        body.len() >= MEASURED_ANSWER_BYTES,
        "the fixture has to be past the {TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES}-byte page for this case to mean \
         anything; the answer was {} byte(s)",
        body.len()
    );
    let rendered: Value = serde_json::from_slice(body).expect("the answer body is the state JSON");
    assert_eq!(
        rendered["change"],
        json!({"name": name, "enabled": enabled}),
        "the answer has to name the switch it made: {rendered}"
    );
    assert!(
        rendered.get("omittedDisabled").is_none(),
        "the answer still counts what it left out; `state.disabled` has to be the whole set: \
         {rendered}"
    );
    assert!(
        rendered["note"].is_string(),
        "the answer has to say that delivery may shorten the text it reaches the model with: \
         {rendered}"
    );
    let switches = rendered["state"]["disabled"]
        .as_array()
        .expect("the answer carries `state.disabled`");
    assert_eq!(
        switches.len(),
        expected.len(),
        "the answer carries {} of {} switches",
        switches.len(),
        expected.len()
    );
    assert_eq!(
        rendered["counts"]["disabled"],
        json!(expected.len()),
        "the catalogue count and the state have to describe the same switches: {rendered}"
    );
    assert_eq!(
        rendered["state"]["disabled"],
        json!(expected),
        "`state.disabled` must be the complete sorted snapshot, not a rendering that fitted a page"
    );
    let details = execution
        .details
        .as_ref()
        .expect("skill.update answers with the whole new state");
    assert_eq!(
        details["state"]["disabled"], rendered["state"]["disabled"],
        "`details.state` and the answer's `state` have to be one snapshot, element for element"
    );
    assert!(
        details["state"].get("omittedDisabled").is_none(),
        "`details.state` carries the retired rendering form: {}",
        details["state"]
    );
    rendered
}

/// The one refusal every read of a switched-off skill has to be: the user's decision, named as
/// such, and never "not found" — a reader sent looking for a file that is right there learns
/// nothing.
fn assert_switched_off(execution: &pet_kernel::ports::ToolExecution, name: &str) {
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "{name} was handed over although it is switched off: {}",
        execution.summary
    );
    assert_eq!(
        execution.error_class,
        Some(ErrorClass::PermissionDenied),
        "{name}: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("switched off"),
        "{name} was refused without saying it is switched off: {}",
        execution.summary
    );
}

/// Close → lose every instance → reopen from the recorded answer → the read is still refused.
///
/// This is the shape the defect had: the answer held the *rendered* list, so a list that had to be
/// cut for the page was also cut for the store, and the names it lost came back on at the next
/// start.
#[test]
fn a_switch_carried_by_the_answer_survives_a_restart() {
    let fixture = fixture("answer");
    let record_path = fixture.root.join("branch-log").join("skill-state.json");
    let runtime = runtime();
    let expected = fixture.expected_after_the_turn();

    // Earlier turns: the record already says 80 skills are off, in the shape every answer writes.
    record(
        &record_path,
        &json!({"state": {"disabled": fixture.already_off.clone()}}),
    );
    let update = SkillUpdate::new(fixture.config.clone(), recorded(&record_path));
    let answer = run(
        &runtime,
        &update,
        &fixture.root,
        json!({"name": "zzz-last", "enabled": false}),
    );
    assert_eq!(answer.outcome, Outcome::Succeeded, "{}", answer.summary);

    // 1. The answer really is far past one page, and it still carries every switch — otherwise the
    //    round trip below would compare one full list against another and prove nothing about a
    //    state too big to render.
    let answered = assert_answer_carries_every_switch(&answer, &expected, "zzz-last", false);

    // 2. The host folds that recorded state; the branch log keeps the answer's body, so the bytes
    //    written here are the bytes a restart has to read.
    record(&record_path, &answered);
    drop(update);
    drop(answer);

    // A restart: the config is a plain value, so the only thing that can carry a decision from
    // here to there is the record on disk.
    let reopened = fixture.config.clone();
    let state = recorded(&record_path);
    let reader = SkillRead::new(reopened.clone(), Some(state.clone()));

    // The switch this turn made, and one that was already off — the second is the one a trimmed
    // rendering dropped first (it sorts last among the fillers), and a restart that read the
    // rendering switched it back on.
    assert_switched_off(
        &run(
            &runtime,
            &reader,
            &fixture.root,
            json!({"name": "zzz-last"}),
        ),
        "zzz-last",
    );
    let lost_first = filler(FILLERS - 1);
    assert_switched_off(
        &run(
            &runtime,
            &reader,
            &fixture.root,
            json!({"name": lost_first}),
        ),
        &lost_first,
    );

    // The catalogue says the same thing, by name.
    let listing = SkillList::new(reopened.clone(), Some(state));
    let report = run(&runtime, &listing, &fixture.root, json!({}))
        .details
        .expect("skill.list reports rows");
    let rows = report["skills"].as_array().expect("rows");
    let row = rows
        .iter()
        .find(|row| row["name"] == json!("zzz-last"))
        .expect("the switched-off skill is still a row");
    assert_eq!(row["status"], json!("disabled"), "{row}");
    assert_eq!(row["enabled"], json!(false), "{row}");

    // Anti-happy-path: the refusals above are the switch, not a catalogue that refuses
    // everything. A skill nobody switched off still reads.
    let live = run(
        &runtime,
        &SkillRead::new(reopened, Some(recorded(&record_path))),
        &fixture.root,
        json!({"name": "mmm-live"}),
    );
    assert_eq!(live.outcome, Outcome::Succeeded, "{}", live.summary);
    let body = String::from_utf8_lossy(live.output.as_deref().unwrap_or_default()).to_string();
    assert!(
        body.contains("the body of a skill nobody switched off"),
        "{body}"
    );

    // 3. And what the record holds is every switch, not what fitted on the page.
    let kept: Value =
        serde_json::from_slice(&std::fs::read(&record_path).expect("read the record back"))
            .expect("the record is the JSON the answer wrote");
    assert_eq!(
        kept["state"]["disabled"],
        json!(expected),
        "the record must keep every switch, not the rendering a page had room for: {}",
        kept["state"]
    );
    assert!(
        kept.get("omittedDisabled").is_none(),
        "the record carries the retired `omittedDisabled` form: {kept}"
    );

    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The same round trip through the other home: the user's settings file, which the page and the
/// tools share.
///
/// Here the durable copy is written by `skill.update` itself, so the read-back proves the file was
/// written whole — and the answer is held to the same contract as the branch-log home: the
/// complete `state.disabled`, no `omittedDisabled`, and `details.state` that same snapshot.
#[test]
fn a_switch_written_to_the_users_settings_file_survives_a_restart() {
    let fixture = fixture("settings-file");
    let path = fixture.root.join("harness").join("skills.json");
    SkillStateFile::new(&path)
        .write(&fixture.already_off)
        .expect("seed the switches earlier turns made");
    let runtime = runtime();
    let expected = fixture.expected_after_the_turn();

    let file = SkillStateFile::new(&path);
    let state: Arc<dyn SkillState> = Arc::new(FileSkillState::new(file.clone()));
    let update = SkillUpdate::new(fixture.config.clone(), state).with_state_file(file.clone());
    let answer = run(
        &runtime,
        &update,
        &fixture.root,
        json!({"name": "zzz-last", "enabled": false}),
    );
    assert_eq!(answer.outcome, Outcome::Succeeded, "{}", answer.summary);

    assert_answer_carries_every_switch(&answer, &expected, "zzz-last", false);
    let details = answer
        .details
        .as_ref()
        .expect("the answer names the file it wrote");
    assert_eq!(
        details["stateFile"],
        json!(path.display().to_string()),
        "the answer has to name the file it wrote, or nobody can check it from the page's side"
    );
    assert_eq!(
        file.read().expect("read the user's file back"),
        expected,
        "the page reads this file; a switch that is not in it is a switch the page never made"
    );
    drop(update);
    drop(answer);

    // A restart reads the file, not this process.
    let state: Arc<dyn SkillState> = Arc::new(FileSkillState::new(SkillStateFile::new(&path)));
    let reader = SkillRead::new(fixture.config.clone(), Some(state));
    assert_switched_off(
        &run(
            &runtime,
            &reader,
            &fixture.root,
            json!({"name": "zzz-last"}),
        ),
        "zzz-last",
    );
    let lost_first = filler(FILLERS - 1);
    assert_switched_off(
        &run(
            &runtime,
            &reader,
            &fixture.root,
            json!({"name": lost_first}),
        ),
        &lost_first,
    );

    let _ = std::fs::remove_dir_all(&fixture.root);
}
