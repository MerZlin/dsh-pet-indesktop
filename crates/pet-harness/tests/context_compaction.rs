//! A compaction is a durable fact, not a decision every build makes again.
//!
//! The defects these tests pin, in the shape they appeared:
//!
//! - `build_context` passed `prior: None` on every call, so the context revision was
//!   always 1 and each round re-decided the cut from scratch;
//! - the summary was recomputed from whatever records the window still held, so the
//!   same history produced a different prefix on the next turn — the prefix drifted
//!   under a cache epoch that is supposed to mean "these bytes are unchanged";
//! - `Category::ContextCompaction` was declared and never produced: the durable log
//!   had no record of a cut at all;
//! - `read_recent_events(4_000)` dropped older history with a diagnostic, so a long
//!   session silently lost the records behind its own summary.
//!
//! The rules: a cut is written once as a `context_compaction` event (summary blob,
//! range, revision, epoch), every later assembly *reads* it, a new turn only appends,
//! and a window that cannot read the whole log says so in the record instead of
//! forgetting it.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{ModelLimits, PermissionMode};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

/// A window small enough that a handful of turns does not fit it: the budget the
/// tests state instead of inheriting the scripted provider's 131k default.
///
/// The room available to *history* is smaller than the number: every request also
/// carries the tool declarations, and those are part of what the endpoint counts
/// (`contracts/context.md` §7.1 `toolSchemaTokens`). A window under the tool set's own
/// cost cannot hold a conversation at all, whatever the history is — so the fixture
/// states a window a real small model would declare, not 1 200.
const SMALL_WINDOW: ModelLimits = ModelLimits {
    context_window: 9_000,
    max_output_tokens: 400,
};

/// A window in which **one** cut is enough for the twenty seeded turns, and in which the
/// one message a second process submits still fits afterwards.
///
/// `SMALL_WINDOW` predates the semantic summary (W9-SUMKEY/F4): with a 9 000-token window a
/// cut left a prompt the *same* assembly cut again one turn later, so "one cut, then a restart
/// reads it" was not the state under test. The band between "does not cut" and "cuts twice" is
/// measured, never guessed, and both ends are read off the cut record's own
/// `contextComposition`:
///
/// * the tool declarations are 8 241 tokens of **every** request (17 declarations, 32 943
///   bytes of schema) — a fixed charge the history has to fit around, so the room a window
///   leaves for history is roughly `window − 400 (reserved output) − 8 241 − 1 138 (system
///   prompt)`; one long tool description moves all of it;
/// * the proportional fold trigger is 0.8 of the window, so "the twenty uncut turns fold"
///   requires their ~18 600 prompt tokens to exceed `0.8 * window − 400`, while "the restart
///   does not fold again" requires the post-cut prompt (~12 044) plus one turn (~305) to stay
///   under the same trigger;
/// * at 12 000 that room was 173 tokens after one cut — less than the ~300-token message the
///   restarted process submits — so the restart cut a second time, correctly;
/// * at 16 000 the old exact-window trigger left 3 556 tokens, but the 0.8 trigger leaves only
///   ~356 tokens after the cut, and one restart turn (~305 tokens) together with the reserve
///   crossed it. At 22 000 the twenty uncut turns still fold (their prompt plus reserve is
///   over the 22 000-token window) and the post-cut 12 044-token prompt keeps ~4 800 tokens
///   of headroom to the 0.8 trigger, so exactly one cut happens and the restart reads it.
///
/// Re-read those two numbers off the record (`toolSchemaTokens`, `estimatedInputTokens`) when
/// a tool's description changes; the digits here are the measurement, not the rule.
const ONE_CUT_WINDOW: ModelLimits = ModelLimits {
    context_window: 22_000,
    max_output_tokens: 400,
};

/// A summary the model could really have written, so the compaction request gets a
/// usable answer instead of prose: `unfinished` is the only required key.
const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the acceptance check was never run"],"facts":[],"decisions":[]}"#;

/// How many entries each section of a summary keeps before its oldest are condensed away.
///
/// Mirrors `SUMMARY_*_KEPT` in `pet-context`: they are the reason a later cut may *legitimately*
/// drop an entry an earlier cut recorded, so a test that claims "nothing is rewritten" has
/// to state them rather than assume they are unlimited.
const SUMMARY_FACTS_KEPT: usize = 6;
const SUMMARY_FAILURES_KEPT: usize = 4;
const SUMMARY_FILES_KEPT: usize = 4;
const SUMMARY_DECISIONS_KEPT: usize = 3;

/// The `key` of every entry one section of a summary blob holds, in the order it holds them.
fn entry_keys(document: &Value, section: &str) -> Vec<String> {
    document
        .pointer(&format!("/sections/{section}"))
        .and_then(Value::as_array)
        .map(|entries| {
            entries
                .iter()
                .filter_map(|entry| entry["key"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

#[derive(Clone)]
struct Layout {
    root: PathBuf,
    workspace: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-compaction-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("input.txt"), "the file the model reads").expect("seed file");
        Layout { root, workspace }
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn identity(epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:context",
        epoch,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
}

fn open_store(layout: &Layout, epoch: u64) -> Store {
    Store::open(StoreOptions::new(
        layout.root.join("store"),
        "profile:test",
        "instance:context",
        epoch,
    ))
    .expect("store opens")
}

fn passing_spec(layout: &Layout) -> VerifySpec {
    let argv: Vec<String> = if cfg!(windows) {
        ["cmd", "/c", "exit 0"]
    } else {
        ["sh", "-c", "exit 0"]
    }
    .iter()
    .map(|part| part.to_string())
    .collect();
    VerifySpec {
        mode: VerifyMode::Command,
        command: argv,
        cwd: layout.workspace.clone(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

/// The body of one seeded turn: long enough that the token estimate is real.
fn seeded_body(label: &str, seed: u64) -> String {
    format!("{label} {seed} {}", "x".repeat(1_200))
}

fn digest(seed: char) -> String {
    format!("sha256:{}", seed.to_string().repeat(64))
}

fn reference(seed: char, preview: &str) -> Value {
    let digest = digest(seed);
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": preview.len(),
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

/// Writes `turns` complete turns into the log the way earlier turns really did:
/// a user intent and the model's answer, durable and published.
///
/// One transaction for the batch: this is a store fixture, not a performance test.
fn seed_turns(store: &Store, session: &str, branch: &str, epoch: u64, turns: u64) -> u64 {
    let mut events = Vec::new();
    for turn in 0..turns {
        let turn_id = format!("turn:seed{}", turn + 1);
        let identity = identity(epoch).with_turn(&turn_id);
        let task = seeded_body("seeded task", turn + 1);
        events.push(NewEvent::new(
            format!("event:seed{}-user", turn + 1),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:seed{}", turn + 1),
                "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": digest('a'),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference('b', &task),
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
                "blocks": [{"kind": "text", "text": seeded_body("seeded answer", turn + 1)}],
            }),
        ));
    }
    let written = store.append_events(events).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(session, branch, last)
        .expect("publish the seed");
    last
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    epoch: u64,
}

impl Fixture {
    fn new(layout: &Layout, epoch: u64, script: Script) -> Fixture {
        let store = open_store(layout, epoch);
        Fixture {
            layout: layout.clone(),
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            epoch,
        }
    }

    /// Removes the fixture's directory.
    ///
    /// The store is dropped first: on Windows an open SQLite handle keeps its files
    /// undeletable, so a cleanup that runs while the store lives leaves a store tree in
    /// the temp directory on every run — and the window fixture writes megabytes of
    /// blobs.
    fn cleanup(self) {
        let Fixture { layout, store, .. } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(&layout.root);
    }

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            // A write is an `ask`; the broker below is the human who allows it.
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        tweak(&mut config);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.layout.workspace),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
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

    /// A submission for this turn, accepted and referenced the way a real client
    /// makes one.
    fn request(&self, submission: &str, text: &str) -> TurnRequest {
        let spec = passing_spec(&self.layout);
        self.submit(submission, text, spec)
    }

    /// A submission whose declared check is `check`: a program with its own exit
    /// status, the way a real verification is declared.
    fn request_with(&self, submission: &str, text: &str, check: &Path) -> TurnRequest {
        let command: Vec<String> = if cfg!(windows) {
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                pet_kernel::paths::native_path(&display(check)),
            ]
        } else {
            vec![check.display().to_string()]
        };
        self.submit(
            submission,
            text,
            VerifySpec {
                mode: VerifyMode::Command,
                command,
                cwd: self.layout.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            },
        )
    }

    fn submit(&self, submission: &str, text: &str, spec: VerifySpec) -> TurnRequest {
        let payload = json!({
            "text": text,
            "verification": {
                "command": spec.command,
                "cwd": display(&spec.cwd),
                "expectExitCode": 0,
            },
        });
        let turn_id = format!("turn:{}", submission.replace(':', "-"));
        let identity = identity(self.epoch).with_turn(&turn_id);
        let dedup = DedupKey::from_identity(&identity, submission);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                &format!("receipt:{}", submission.replace(':', "-")),
                None,
            )
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity,
            submission_id: submission.to_string(),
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

    async fn run(&self, submission: &str, text: &str) -> TurnReport {
        let request = self.request(submission, text);
        self.runner(|_| {})
            .run_turn(request, self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn compactions(&self) -> Vec<EventEnvelope> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ContextCompaction)
            .collect()
    }

    fn blob_json(&self, digest: &str) -> Value {
        let bytes = self.store.get_blob(digest).expect("blob readable");
        serde_json::from_slice(&bytes).expect("blob is JSON")
    }
}

fn contract_validator() -> jsonschema::Validator {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join("events.schema.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let schema: Value = serde_json::from_str(&text).expect("schema JSON");
    jsonschema::validator_for(&schema).expect("schema compiles")
}

/// A record that is not schema-valid is not a fact: the payload shape is where the
/// contract says what a cut may claim.
fn assert_schema_valid(event: &EventEnvelope) {
    let validator = contract_validator();
    let value = serde_json::to_value(event).expect("event serializes");
    let errors: Vec<String> = validator
        .iter_errors(&value)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "event {} is not schema-valid:\n{}\nrecord: {}",
        event.event_id,
        errors.join("\n"),
        serde_json::to_string_pretty(&value).unwrap_or_default()
    );
}

/// A check that fails while the report does not exist: a real program with a real
/// exit status, the shape `latexmk` and `pytest` have.
fn write_check_script(workspace: &Path, name: &str, report: &Path) -> PathBuf {
    if cfg!(windows) {
        let path = workspace.join(format!("{name}.bat"));
        let body = format!(
            "@echo off
if exist \"{}\" exit /b 0
echo the report is missing 1>&2
exit /b 1
",
            pet_kernel::paths::native_path(&display(report))
        );
        std::fs::write(&path, body).expect("check script");
        path
    } else {
        let path = workspace.join(format!("{name}.sh"));
        let body = format!(
            "#!/bin/sh
if [ -f '{}' ]; then exit 0; fi
echo 'the report is missing' >&2
exit 1
",
            display(report)
        );
        std::fs::write(&path, body).expect("check script");
        path
    }
}

fn summary_text(payload: &Value) -> String {
    payload["summaryRef"]["preview"]
        .as_str()
        .unwrap_or_default()
        .to_string()
}

/// The summary text the record points at, in full.
///
/// `summaryRef.preview` is a capped projection, and a summary that keeps the user's own
/// asks passes the cap: comparing a prompt against the preview would then be comparing
/// it against a truncation marker instead of the text.
fn full_summary(fixture: &Fixture, payload: &Value) -> String {
    let digest = payload["summaryRef"]["digest"]
        .as_str()
        .expect("summary digest");
    fixture.blob_json(digest)["text"]
        .as_str()
        .unwrap_or_default()
        .to_string()
}

// ---------------------------------------------------------------------------
// The cut is written once, and the request carries it
// ---------------------------------------------------------------------------

/// Over the window: the turn folds, the fold is one durable record with a summary
/// blob and a range, and the next request carries the summary instead of replaying
/// ordinary folded messages; the original goal and real steering remain in live blocks.
#[tokio::test(flavor = "multi_thread")]
async fn a_fold_is_one_durable_record_and_the_request_carries_its_summary() {
    let layout = Layout::new("writes-record");
    let script = Script::new(vec![ScriptedTurn::text("done")]).with_limits(SMALL_WINDOW);
    let fixture = Fixture::new(&layout, 1, script);
    seed_turns(&fixture.store, "session:s1", "branch:b1", 1, 20);

    let report = fixture
        .run("submission:turn1", &seeded_body("the current task", 99))
        .await;
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "the turn must finish on its declared verification: {report:?}"
    );

    let records = fixture.compactions();
    assert_eq!(
        records.len(),
        1,
        "one cut, one record; got {}",
        records.len()
    );
    let record = &records[0];
    assert_schema_valid(record);
    let payload = &record.payload;
    assert_eq!(payload["reason"], "budget");
    assert_eq!(payload["splitsToolPair"], false);
    assert_eq!(payload["eventRange"]["fromSequence"], 1);
    assert!(payload["eventRange"]["toSequence"].as_u64().unwrap_or(0) >= 1);
    assert_eq!(
        payload["contextRevision"], 1,
        "the first assembly of the first turn is revision 1"
    );
    assert_eq!(
        payload["losslessPointer"]["eventRangeStart"], payload["eventRange"]["fromSequence"],
        "the pointer names the range the summary folded"
    );
    // K2: the pointer is lossless because the folded records are a blob of their own.
    let raw_digest = payload["losslessPointer"]["rawRef"]["digest"]
        .as_str()
        .unwrap_or_else(|| panic!("losslessPointer.rawRef is required (K2): {payload}"));
    let raw = fixture
        .store
        .get_blob(raw_digest)
        .expect("the folded records are readable from the record");
    let raw: Value = serde_json::from_slice(&raw).expect("the raw range is JSON");
    let folded: &Vec<Value> = raw.as_array().expect("an array of records");
    assert!(
        !folded.is_empty(),
        "the raw reference must hold the records the cut folded"
    );
    let folded_to = payload["eventRange"]["toSequence"]
        .as_u64()
        .expect("toSequence");
    assert!(
        folded
            .iter()
            .all(|record| record["sequence"].as_u64().unwrap_or(0) <= folded_to),
        "rawRef holds the folded range, not some other range"
    );

    // The summary is a blob with the text and the numbers behind the cut.
    let digest = payload["summaryRef"]["digest"]
        .as_str()
        .expect("summary digest");
    let document = fixture.blob_json(digest);
    let text = document["text"].as_str().expect("summary text");
    assert!(
        text.contains("earlier turn(s)") && text.contains("durable log"),
        "the summary names what it folded and where the records still are: {text}"
    );
    assert!(
        document["tokens"]["foldedEvents"].as_u64().unwrap_or(0) > 0,
        "the record carries the numbers behind the cut: {document}"
    );
    assert!(document["tokens"]["foldedTokens"].as_u64().unwrap_or(0) > 0);
    assert!(
        !summary_text(payload).is_empty(),
        "the record states its summary without a blob fetch"
    );

    // The request is the prefix + summary + kept turns + live goal blocks, and the
    // current task is present without replaying the folded ordinary messages.
    let request = fixture.provider.last_request().expect("a request");
    assert!(
        request.messages[1]
            .text
            .starts_with("[earlier context, summarised]"),
        "the summary is part of the stable prefix: {:#?}",
        request.messages
    );
    assert!(
        request.messages[1]
            .text
            .contains(&text[..text.len().min(40)]),
        "the request carries the same summary the record holds"
    );
    assert!(
        request
            .messages
            .iter()
            .any(|message| message.text.contains("the current task 99")),
        "the current turn is never folded away: {:#?}",
        request.messages
    );
    let live_blocks: Vec<_> = request
        .messages
        .iter()
        .skip(2)
        .filter(|message| message.text.starts_with("[live context:"))
        .collect();
    assert_eq!(
        live_blocks.len(),
        1,
        "the request has one live goal/environment block: {:#?}",
        request.messages
    );
    let live = live_blocks[0].text.as_str();
    assert!(
        live.contains("[live context] goal.objective") && live.contains("seeded task 1 "),
        "the original objective survives compaction verbatim in the live block: {live}"
    );
    assert!(
        live.contains("goal.steering")
            && live.contains("seeded task 18 ")
            && live.contains("seeded task 19 "),
        "accepted steering remains live rather than being reduced to the fold summary: {live}"
    );
    for index in 1..=19 {
        let folded = format!("seeded task {index} ");
        assert!(
            request
                .messages
                .iter()
                .skip(2)
                .filter(|message| !message.text.starts_with("[live context:"))
                .all(|message| !message.text.contains(&folded)),
            "folded ordinary message {index} is replayed after the summary: {:#?}",
            request.messages
        );
    }
    fixture.cleanup();
}

/// Two rounds and a verification follow-up re-enter the same turn: they append, and
/// they do not write the cut a second time.
#[tokio::test(flavor = "multi_thread")]
async fn later_rounds_append_and_never_write_the_cut_again() {
    let layout = Layout::new("appends");
    let file = layout.workspace.join("input.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": display(&file)}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("read it"),
    ])
    .with_limits(SMALL_WINDOW);
    let fixture = Fixture::new(&layout, 1, script);
    seed_turns(&fixture.store, "session:s1", "branch:b1", 1, 20);

    fixture
        .run("submission:turn1", &seeded_body("the current task", 99))
        .await;

    let records = fixture.compactions();
    assert_eq!(records.len(), 1, "a second round is not a second cut");
    let summary = full_summary(&fixture, &records[0].payload);
    assert!(!summary.is_empty());

    // Both requests of the turn carry the same summary: the second round appended a
    // tool round trip to the prompt, it did not re-decide where the cut goes.
    let request = fixture.provider.last_request().expect("a request");
    assert!(
        request.messages[1].text.contains(&summary),
        "the second round reuses the summary the first one wrote:\n{}\nvs\n{:#?}",
        summary,
        request.messages
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// A restart reads the fact; it does not invent a new one
// ---------------------------------------------------------------------------

/// The process that folded is gone. The next one reads the record, sends the same
/// summary, and writes no second cut for history it already folded.
#[tokio::test(flavor = "multi_thread")]
async fn a_restart_reads_the_recorded_cut_instead_of_folding_again() {
    let layout = Layout::new("restart");
    let script = Script::new(vec![ScriptedTurn::text("done")]).with_limits(ONE_CUT_WINDOW);
    let first = Fixture::new(&layout, 1, script);
    seed_turns(&first.store, "session:s1", "branch:b1", 1, 20);
    first
        .run("submission:turn1", &seeded_body("the first task", 1))
        .await;
    let record = first.compactions().pop().expect("a cut was written");
    let folded_summary = full_summary(&first, &record.payload);
    let folded_epoch = record.payload["cacheEpoch"]
        .as_str()
        .expect("epoch")
        .to_string();
    // K3: the record states the epoch the cut *ended*; the request that follows it
    // carries the new one. Neither is a number the other path computes for itself.
    // The seeded turns carry no usage block; this turn's own answer does, and it is
    // the one whose epoch has to agree with the record.
    let first_answer = first
        .events()
        .into_iter()
        .find(|event| {
            event.category == Category::ModelMessage && event.payload.get("usage").is_some()
        })
        .expect("the turn's own answer");
    let request_epoch = first_answer.payload["usage"]["epochId"]
        .as_str()
        .expect("the request epoch")
        .to_string();
    assert_ne!(
        request_epoch, folded_epoch,
        "a cut opens a new epoch: the record names the old one (K3)"
    );
    assert!(
        folded_epoch.starts_with("epoch:") && request_epoch.starts_with("epoch:"),
        "both are epoch ids: {folded_epoch} vs {request_epoch}"
    );
    let first_prompt = first.provider.last_request().expect("a request").messages;
    let retained = first
        .store
        .read_all_events("session:s1", "branch:b1")
        .expect("events")
        .len();
    drop(first.store);

    // A new process: nothing of the previous one survives in memory.
    let script = Script::new(vec![ScriptedTurn::text("again")]).with_limits(ONE_CUT_WINDOW);
    let second = Fixture::new(&layout, 2, script);
    second
        .run("submission:turn2", &seeded_body("the second task", 2))
        .await;

    let records = second.compactions();
    assert_eq!(
        records.len(),
        1,
        "the restart wrote a second cut for history it had already folded:\n{:#?}",
        records
            .iter()
            .map(|event| event.payload.clone())
            .collect::<Vec<_>>()
    );
    let prompt = second.provider.last_request().expect("a request").messages;
    assert!(
        prompt[1].text.contains(&folded_summary),
        "the restarted process sends the summary it read:\n{}\n{:#?}",
        folded_summary,
        prompt
    );
    assert!(
        prompt.len() >= first_prompt.len(),
        "the new turn appends to what was sent before: {} then {}",
        first_prompt.len(),
        prompt.len()
    );
    assert!(
        second
            .store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .len()
            > retained,
        "the restart appended instead of rewriting"
    );
    second.cleanup();
}

// ---------------------------------------------------------------------------
// The read window is a ceiling, not a licence to forget
// ---------------------------------------------------------------------------

/// More events than one assembly may read. The records the window dropped become a
/// recorded cut with the range they occupied — not a diagnostic and not silence.
#[tokio::test(flavor = "multi_thread")]
async fn a_read_window_that_dropped_records_produces_a_recorded_cut() {
    let layout = Layout::new("window");
    // 2 015 turns = 4 030 records, more than the 4 000-record read window.
    let script = Script::new(vec![ScriptedTurn::text("done")]);
    let fixture = Fixture::new(&layout, 1, script);
    let seeded = seed_turns(&fixture.store, "session:s1", "branch:b1", 1, 2_015);
    assert_eq!(seeded, 4_030);

    fixture
        .run(
            "submission:turn1",
            &seeded_body("the task at the bottom", 9),
        )
        .await;

    let records = fixture.compactions();
    assert_eq!(records.len(), 1, "one cut for one assembly");
    let payload = &records[0].payload;
    assert_schema_valid(&records[0]);
    assert_eq!(
        payload["reason"], "overflow",
        "the record names the window, not the token budget: {payload}"
    );
    assert_eq!(payload["eventRange"]["fromSequence"], 1);
    let folded_to = payload["eventRange"]["toSequence"]
        .as_u64()
        .expect("toSequence");
    assert!(
        folded_to >= 4_000,
        "the cut has to cover what the window could not read ({folded_to} folded)"
    );

    // The records are still in the log: the summary points at them, it does not stand
    // in for deleting them.
    let events = fixture.events();
    assert!(
        events.iter().any(|event| event.sequence == 1),
        "the earliest record must still be in the durable log"
    );

    // And the turn's own task reached the model.
    let request = fixture.provider.last_request().expect("a request");
    assert!(
        request
            .messages
            .iter()
            .any(|message| message.text.contains("the task at the bottom 9")),
        "the newest turn is never dropped by the window: {:#?}",
        request.messages
    );
    assert!(
        request.messages[1]
            .text
            .starts_with("[earlier context, summarised]"),
        "{:#?}",
        request.messages
    );
    // The prompt fits the window the model declared: the cut did its job.
    let estimated: u64 = request
        .messages
        .iter()
        .map(|message| {
            pet_context_tokens(&message.text)
                + pet_context_tokens(&message.reasoning)
                + 4
                + message
                    .tool_calls
                    .iter()
                    .map(|call| {
                        pet_context_tokens(&call.name) + pet_context_tokens(&call.arguments)
                    })
                    .sum::<u64>()
        })
        .sum();
    assert!(
        estimated <= SMALL_WINDOW.context_window,
        "the assembled prompt is {estimated} tokens against a {} token window: the cut did          not make it fit",
        SMALL_WINDOW.context_window
    );
    fixture.cleanup();
}

/// The same arithmetic `pet_context` uses, so a limit in this test is the loop's
/// limit and not a second opinion.
fn pet_context_tokens(text: &str) -> u64 {
    (text.len() as u64).div_ceil(4)
}

// ---------------------------------------------------------------------------
// Usage and cache accounting across a fold
// ---------------------------------------------------------------------------

/// After a fold the two requests of the turn agree on the epoch of the prefix, the
/// input is charged in full, and the cache observation does not claim a hit or a miss
/// it did not observe.
#[tokio::test(flavor = "multi_thread")]
async fn usage_and_cache_accounting_survive_a_fold() {
    let layout = Layout::new("usage");
    let file = layout.workspace.join("input.txt");
    let script = Script::new(vec![
        // Consumed by the summary request the cut issues **before** the round it belongs
        // to. A compaction request is a real model request (W9-SUMKEY/F4: the summary is
        // written by the model, validated, and then only read), so the script has to
        // answer it — otherwise this turn's own rounds shift by one and the scripted
        // model answers the wrong request.
        ScriptedTurn::text(SUMMARY_ANSWER),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": display(&file)}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("read it"),
    ])
    .with_limits(ONE_CUT_WINDOW);
    let fixture = Fixture::new(&layout, 1, script);
    seed_turns(&fixture.store, "session:s1", "branch:b1", 1, 20);
    let (record_epoch, report) = {
        let report = fixture
            .run("submission:turn1", &seeded_body("the current task", 99))
            .await;
        let record = fixture.compactions().pop().expect("a cut");
        let epoch = record.payload["cacheEpoch"]
            .as_str()
            .expect("epoch")
            .to_string();
        (epoch, report)
    };

    // The fold's own request is a request like any other, and the turn's ledger has to
    // say so: one row per request, in the order they were made, with the summary named as
    // a summary. A budget read off a ledger that hides a request is not a budget.
    let kinds: Vec<&str> = report
        .request_usage
        .iter()
        .map(|row| row.request_kind.as_str())
        .collect();
    assert_eq!(
        kinds,
        ["compaction", "planner", "answer"],
        "every request the turn made is a row, including the one that wrote the summary"
    );

    let answers: Vec<EventEnvelope> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ModelMessage)
        .collect();
    // The seeded turns carry no usage block; the turn's own answers do.
    let rows: Vec<&Value> = answers
        .iter()
        .filter_map(|event| event.payload.get("usage"))
        .collect();
    assert_eq!(rows.len(), 2, "one row per request: {rows:#?}");
    for row in &rows {
        assert_eq!(
            row["accountingBasis"], "full_input",
            "cached tokens are a subset of the input, never a replacement for it: {row}"
        );
        assert_eq!(
            row["inputTokens"], 10,
            "the provider's full input is what is charged: {row}"
        );
    }
    assert_ne!(
        rows[0]["epochId"],
        record_epoch.as_str(),
        "K3: the record names the epoch the cut ended, the request carries the next one: {:#?}",
        rows[0]
    );
    assert!(
        rows[0]["epochId"]
            .as_str()
            .unwrap_or_default()
            .starts_with("epoch:"),
        "{:#?}",
        rows[0]
    );
    assert_eq!(
        rows[0]["cache"]["prefixEpochUnchanged"], false,
        "the first request of a turn has no previous epoch to compare with: {:#?}",
        rows[0]
    );
    assert_eq!(
        rows[0]["cache"]["cachedDelta"],
        Value::Null,
        "an unobserved delta is null, not a fabricated 0: {:#?}",
        rows[0]
    );
    assert_eq!(
        rows[1]["cache"]["previousEpochId"], rows[0]["epochId"],
        "the second row names the epoch before it: {:#?}",
        rows[1]
    );
    // The tool round trip appended to the prefix, so the second epoch is a different
    // one — but it is *derived* from the same cut, not from a re-decision about where
    // the cut goes.
    assert!(rows[1]["epochId"].is_string());
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// A verification follow-up is another round, not another cut
// ---------------------------------------------------------------------------

/// The verifier said no, the finding went back to the model, and the model answered
/// again — in the same turn, on the same cut. The follow-up appends to the prompt and
/// never rewrites the summary it inherited.
#[tokio::test(flavor = "multi_thread")]
async fn a_verification_follow_up_appends_without_touching_the_cut() {
    let layout = Layout::new("follow-up");
    let report = layout.workspace.join("report.txt");
    let check = write_check_script(&layout.workspace, "check", &report);
    // The model answers, the check rejects the missing file, the finding reaches the
    // model, and only the second answer — after the write — passes it.
    let script = Script::new(vec![
        ScriptedTurn::text("first answer"),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&report), "content": "done"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("wrote the report"),
    ])
    .with_limits(SMALL_WINDOW);
    let fixture = Fixture::new(&layout, 1, script);
    seed_turns(&fixture.store, "session:s1", "branch:b1", 1, 20);

    let request = fixture.request_with("submission:turn1", &seeded_body("the task", 7), &check);
    let report = fixture
        .runner(|_| {})
        .run_turn(request, fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "the second answer had to pass the check: {report:?}"
    );
    assert!(
        report.model_calls >= 3,
        "the follow-up is a real model request, not a replay: {} calls",
        report.model_calls
    );

    // The finding this loop hands back is up to 2 KiB, so a follow-up can push the
    // prompt past the window and the cut has to move again. What must never happen is a
    // summary being *rewritten*.
    //
    // The claim used to be checked as a byte prefix ("each summary starts with the one
    // before it"). That is no longer the shape of the fact: since the semantic summary
    // (W9-SUMKEY/F4) a cut **merges** the sections it inherits and re-renders them, so the
    // header line legitimately states the new totals and the pinned slot takes the newest
    // folded task. The old check failed on that re-render alone, while a summary that had
    // silently dropped a remembered detail would also have passed it. The check is now made
    // where the memory actually lives — per section, by entry key, with the sections' own
    // caps taken into account (`SUMMARY_*_KEPT` in `pet-context`): an entry may only go
    // missing once the section is full, i.e. because the newest entries displaced it.
    let records = fixture.compactions();
    assert!(!records.is_empty(), "the turn folded at least once");
    let mut documents: Vec<Value> = Vec::new();
    let mut summaries: Vec<String> = Vec::new();
    for record in &records {
        assert_schema_valid(record);
        let digest = record.payload["summaryRef"]["digest"]
            .as_str()
            .expect("summary digest");
        let document = fixture.blob_json(digest);
        summaries.push(document["text"].as_str().expect("summary text").to_string());
        documents.push(document);
    }
    for pair in documents.windows(2) {
        for (section, cap) in [
            ("facts", SUMMARY_FACTS_KEPT),
            ("failures", SUMMARY_FAILURES_KEPT),
            ("files", SUMMARY_FILES_KEPT),
            ("decisions", SUMMARY_DECISIONS_KEPT),
        ] {
            let before = entry_keys(&pair[0], section);
            let after = entry_keys(&pair[1], section);
            for key in &before {
                assert!(
                    after.contains(key) || after.len() >= cap,
                    "a later cut dropped a {section:?} entry while the section still had \
                     room for it ({}/{cap} kept):\n  lost: {key:?}\n  before: {before:#?}\n  \
                     after: {after:#?}",
                    after.len()
                );
            }
        }
        // The pinned slot is not append-only by design: it is the **newest** folded task,
        // so a later cut must have replaced it, and must still be pinning a task.
        assert_ne!(
            pair[0]["pinnedTask"], pair[1]["pinnedTask"],
            "a later cut pins the newest folded task, not the one before it"
        );
        assert!(
            pair[1]["pinnedTask"]
                .as_str()
                .is_some_and(|task| !task.is_empty()),
            "a later cut still pins the task being worked on: {:#?}",
            pair[1]["pinnedTask"]
        );
    }
    let summary = summaries.last().expect("a summary");
    let prompt = fixture.provider.last_request().expect("a request").messages;
    assert!(
        prompt[1].text.contains(summary.as_str()),
        "the follow-up carries the summary the turn committed:\n{}\n{:#?}",
        summary,
        prompt
    );
    fixture.cleanup();
}

#[derive(Default)]
struct DisplayProbe {
    frames: std::sync::Mutex<Vec<pet_rpc::DisplayFanout>>,
    snapshot_at_summary: std::sync::Mutex<Vec<Option<Value>>>,
    harness: std::sync::Weak<pet_harness::Harness>,
}

impl pet_rpc::Fanout for DisplayProbe {
    fn durable(&self, _event: &EventEnvelope) {}

    fn display(&self, frame: pet_rpc::DisplayFanout) {
        if frame.purpose == pet_loop::DisplayPurpose::CompactionSummary {
            let harness = self.harness.upgrade().expect("live harness");
            self.snapshot_at_summary
                .lock()
                .unwrap()
                .push(pet_rpc::Backend::display_snapshot(
                    harness.as_ref(),
                    &frame.identity.session_id,
                    &frame.identity.branch_id,
                ));
        }
        self.frames.lock().unwrap().push(frame);
    }

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: pet_rpc::ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
        Box::pin(async { panic!("unexpected approval") })
    }
}

async fn observe_display(layout: &Layout, script: Script, seed: bool) -> Arc<DisplayProbe> {
    use pet_rpc::Backend;

    let mut config = pet_harness::HarnessConfig::new(layout.root.join("store"), &layout.workspace);
    config.profile_id = "profile:test".into();
    config.instance_id = "instance:context".into();
    config.instance_epoch = 1;
    let harness = Arc::new(
        pet_harness::Harness::open(config)
            .expect("open harness")
            .with_workflow(pet_harness::ApprovalPolicy::Allow)
            .with_provider(Arc::new(ScriptedProvider::new(script))),
    );
    if seed {
        seed_turns(harness.store(), "session:s1", "branch:b1", 1, 20);
    }
    let probe = Arc::new(DisplayProbe {
        harness: Arc::downgrade(&harness),
        ..DisplayProbe::default()
    });
    harness.attach_fanout(probe.clone());
    let identity = identity(1);
    let submission = "submission:display";
    let payload = json!({"text": seeded_body("read input.txt", 99)});
    let AcceptOutcome::New(receipt) = harness
        .accept(&identity, submission, &payload, None)
        .unwrap()
    else {
        panic!("expected a new submission");
    };
    let turn = harness
        .start_turn(&identity, &receipt, submission, &payload)
        .unwrap()
        .unwrap();
    tokio::time::timeout(std::time::Duration::from_secs(20), async {
        loop {
            let events = harness
                .store()
                .read_all_events("session:s1", "branch:b1")
                .unwrap();
            if events.iter().any(|event| {
                event.category == Category::TurnTerminal
                    && event.identity.turn_id.as_deref() == Some(&turn)
            }) {
                assert!(events.iter().any(|event| event.category
                    == if seed {
                        Category::ContextCompaction
                    } else {
                        Category::ToolResult
                    }));
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("turn reaches terminal");
    probe
}

async fn observe_two_rounds(label: &str) -> Arc<DisplayProbe> {
    let layout = Layout::new(label);
    let mut first = ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".into(),
        arguments: json!({"path": display(&layout.workspace.join("input.txt"))}),
        delay_ms: None,
    }]);
    first.text = "before tool".into();
    first.reasoning = "read".into();
    first.chunk_chars = Some(4);
    let mut second = ScriptedTurn::text("after tool");
    second.reasoning = "check it".into();
    second.chunk_chars = Some(4);
    let probe = observe_display(&layout, Script::new(vec![first, second]), false).await;
    let _ = std::fs::remove_dir_all(&layout.root);
    probe
}

#[tokio::test(flavor = "multi_thread")]
async fn assistant_text_revision_increases_across_tool_rounds() {
    let probe = observe_two_rounds("display-revision").await;
    let frames = probe.frames.lock().unwrap();
    let text: Vec<_> = frames
        .iter()
        .filter(|frame| frame.stream == pet_loop::DisplayStream::AssistantText)
        .collect();
    assert_eq!(text.len(), 6);
    assert_eq!(text[2].full_text, "before tool");
    assert_eq!(text[5].full_text, "after tool");
    let revisions: Vec<_> = text.iter().map(|frame| frame.revision).collect();
    assert!(
        revisions.windows(2).all(|pair| pair[0] < pair[1]),
        "{revisions:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn reasoning_and_text_have_independent_revisions() {
    let probe = observe_two_rounds("per-stream-revision").await;
    let frames = probe.frames.lock().unwrap();
    let revisions = |stream| {
        frames
            .iter()
            .filter(|frame| frame.stream == stream)
            .map(|frame| frame.revision)
            .collect::<Vec<_>>()
    };
    assert_eq!(
        revisions(pet_loop::DisplayStream::AssistantReasoning),
        [1, 2, 3]
    );
    assert_eq!(
        revisions(pet_loop::DisplayStream::AssistantText),
        [1, 2, 3, 4, 5, 6]
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn attach_snapshot_does_not_expose_the_compaction_summary_as_assistant_text() {
    let layout = Layout::new("summary-snapshot");
    let script = Script::new(vec![
        ScriptedTurn::text(SUMMARY_ANSWER),
        ScriptedTurn::text("answer after compaction"),
    ])
    .with_limits(ONE_CUT_WINDOW);
    let probe = observe_display(&layout, script, true).await;
    let _ = std::fs::remove_dir_all(&layout.root);
    let snapshots = probe.snapshot_at_summary.lock().unwrap();
    assert!(
        !snapshots.is_empty(),
        "the real compaction summary must stream"
    );
    assert!(snapshots.iter().all(Option::is_none), "{snapshots:?}");
}

// ---------------------------------------------------------------------------
// A prompt the endpoint counted over the window is not sent again
// ---------------------------------------------------------------------------

/// The window this test declares: room for one request that carries the tool
/// declarations (about 9 400 tokens on this registry) and nothing like the 22 000 tokens the
/// endpoint reports having counted.
const OVER_WINDOW_LIMITS: ModelLimits = ModelLimits {
    context_window: 20_000,
    max_output_tokens: 400,
};

/// `CTX-01` reduced to one tool round.
///
/// On the real run the estimator said the prompt fit (41 818 against a 45 056-token window)
/// while the endpoint counted 47 808 for the same request; the next request went out with a
/// squeezed answer ceiling and the turn failed seven requests later as
/// `length_limit_exhausted`. Here round one reports a count past the declared window, and the
/// second work request must never be sent: the assembler is asked for a cut, finds none (one
/// turn, one round), records why, and the turn stops with `context_overflow_unrecoverable`.
#[tokio::test(flavor = "multi_thread")]
async fn a_prompt_the_endpoint_counted_over_the_window_is_not_sent_again() {
    let layout = Layout::new("over-window");
    let mut first = ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(&layout.workspace.join("input.txt")),
        }),
        delay_ms: None,
    }]);
    // What the endpoint counts is not what this build estimates: the number a real
    // endpoint reported on the same failure was 14 % above the estimate.
    first.input_tokens = Some(OVER_WINDOW_LIMITS.context_window + 2_000);
    let script = Script::new(vec![first, ScriptedTurn::text("the report is written")])
        .with_limits(OVER_WINDOW_LIMITS);
    let fixture = Fixture::new(&layout, 1, script);

    let report = fixture
        .run(
            "submission:over-window",
            "read the file, then write the report",
        )
        .await;

    assert_eq!(
        fixture.provider.call_count(),
        1,
        "the second request would have carried a prompt the endpoint already counted past \
         the declared window"
    );
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Failed,
        "{report:?}"
    );
    let code = report
        .reason_codes
        .first()
        .map(|reason| reason.code.as_str())
        .unwrap_or_default();
    assert_eq!(code, "context_overflow_unrecoverable", "{report:?}");

    // Why no cut was possible is on the record, not only in the failure: the log used to
    // say "over budget" and nothing about the fold.
    let declines: Vec<EventEnvelope> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ContextFoldDeclined)
        .collect();
    assert_eq!(
        declines.len(),
        1,
        "one standing refusal, one record; got {}",
        declines.len()
    );
    let decline = &declines[0];
    assert_schema_valid(decline);
    assert_eq!(decline.payload["reason"], "no_boundary");
    assert_eq!(decline.payload["need"], "budget");
    assert_eq!(
        decline.payload["overBudget"], false,
        "the assembler's own estimate plus reserve still fits the window; the endpoint's \
         count forced the cut, and overBudget states the assembler's measure: {}",
        decline.payload
    );
    assert_eq!(
        decline.payload["windowTokens"],
        OVER_WINDOW_LIMITS.context_window
    );

    fixture.cleanup();
}
