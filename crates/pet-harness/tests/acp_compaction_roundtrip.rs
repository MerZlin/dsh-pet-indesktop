//! A context cut, from the refusal that caused it to the frame a reconnecting client reads.
//!
//! ## Why this file exists
//!
//! The gateway already had a `compaction_update` for the live path and nothing on the replay
//! path, and the projection had no test that could have noticed: a `context_compaction`
//! record is written only when a model's answer says the prompt did not fit, and the scripted
//! provider could not say that. `ScriptedTurn::failing` reports every failure as
//! `ProviderErrorClass::Internal`, while `pet_kernel::overflow::classify` reads a window
//! overrun **only** out of `RequestRejected`. So "the history was compacted" was reachable in
//! a test only against a live socket sending a real HTTP 400 — not through the ACP gateway at
//! all. `ScriptedTurn::fail_with` closes that hole, and this file walks the whole path:
//!
//! 1. **The refusal compacts.** A `RequestRejected` whose message carries
//!    `context_length_exceeded` makes one turn fold the history it already wrote, and the cut
//!    lands as a durable `context_compaction` record with a summary blob. The same sentence
//!    under the old `failing` class does **not** compact — the negative control below is what
//!    says the first test is testing the class and not something incidental.
//! 2. **Live: only a client that asked.** `session/prompt` cuts, and the cut travels as
//!    ACP's `compaction_update` — but only to a client that advertised
//!    `clientCapabilities.session.compaction` at `initialize`.
//! 3. **Silence is still counted.** A client that did not advertise gets zero
//!    `compaction_update` frames, and the `session/load` reply still says how many cuts the
//!    log held: the silence is a choice this gateway made, not an empty history.
//! 4. **Replay puts it back where it was.** After a restart, `session/load` sends the same
//!    `compactionId` again, and in log order: the frame sits between the person's message and
//!    the answer of the turn that chose the cut, not at the head of the transcript and not
//!    dropped out of it.
//!
//! ## Why the trigger is a budget cut here and not an overflow
//!
//! Parts 2-4 drive `pet-harness acp --stdio` as a **separate process**, whose model is a
//! script read from a file. `ProviderErrorClass` has no string spelling — nothing on the wire
//! names it — so a script file cannot state a class, and the overflow trigger is only
//! available to a script built in code (part 1). The separate process instead declares a
//! small `--context-window`, so the *same* durable record is produced by the loop's ordinary
//! budget cut as the history outgrows the window. The record is the same fact either way;
//! what parts 2-4 are about is what the gateway says about it.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver};
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{ModelLimits, PermissionMode, ProviderErrorClass};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, RequestKind, ScriptedBroker,
    SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

/// The endpoint's own words for "the prompt does not fit", in the shape a 400 arrives in.
///
/// `context_length_exceeded` is one of the markers `pet_kernel::overflow` accepts, and the
/// surrounding text is the OpenAI-compatible body this build already parses.
const WINDOW_REFUSAL: &str = r#"400 {"error":{"message":"This model's maximum context length is 8192 tokens. However, your messages resulted in 9123 tokens.","type":"invalid_request_error","code":"context_length_exceeded"}}"#;

/// A summary the model could really have written, so a compaction's own request gets a
/// usable answer instead of prose (`unfinished` is the only required key).
const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the acceptance check was never run"],"facts":[],"decisions":[]}"#;

// ===========================================================================
// Part 1 — the fixture has teeth: a stated class really makes a turn compact
// ===========================================================================

/// A window the seeded history fits in **comfortably**.
///
/// Roomy on purpose, and this is the whole reason part 1 can attribute a cut to the class:
/// the loop folds history for two different reasons — the estimate outgrew the window
/// (`CompactionReason::Budget` from size alone) and the endpoint answered that the request
/// did not fit (`force_fold`, which also lands as `Budget`) — and both write the same
/// `"reason": "budget"` record. A window the seed already outgrows therefore produces a cut
/// with no model call involved at all, and the negative control below would show a cut too:
/// the pair would prove nothing about `ProviderErrorClass`. With this window the size path
/// is silent (the negative control asserts exactly that, by counting model calls), so a cut
/// can only have come from the class the script states.
const ROOMY_WINDOW: ModelLimits = ModelLimits {
    context_window: 60_000,
    max_output_tokens: 2_000,
};

/// The body of one seeded turn: long enough that the token estimate is real
/// (`pet_context::estimate_tokens` is bytes over four).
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

const SESSION: &str = "session:compaction";
const BRANCH: &str = "branch:main";

fn identity(epoch: u64) -> Identity {
    Identity::new(
        "profile:compaction",
        "instance:compaction",
        epoch,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

/// The history a cut has something to fold: complete turns, durable and published, written
/// the way earlier turns really wrote them.
fn seed_turns(store: &Store, epoch: u64, turns: u64) {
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
        .publish_through(SESSION, BRANCH, last)
        .expect("publish the seed");
}

/// One in-process turn, over a real store and a real loop, with a scripted model.
struct LoopFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: std::sync::Arc<ScriptedProvider>,
    epoch: u64,
}

impl LoopFixture {
    fn new(label: &str, script: Script) -> LoopFixture {
        let root = std::env::temp_dir().join(format!(
            "pet-acp-compaction-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let epoch = pet_kernel::time::now_epoch_millis().max(1) as u64;
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:compaction",
            "instance:compaction",
            epoch,
        ))
        .expect("store opens");
        LoopFixture {
            root,
            workspace,
            store,
            provider: std::sync::Arc::new(ScriptedProvider::new(script)),
            epoch,
        }
    }

    fn cleanup(self) {
        // The store goes first: on Windows an open SQLite handle keeps its files undeletable.
        let LoopFixture { root, store, .. } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(root);
    }

    fn runner(&self) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("store"))),
            std::sync::Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: self.provider.script().provider_id.clone(),
                model_id: self.provider.script().model_id.clone(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                ..LoopConfig::default()
            },
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: std::sync::Arc::new(NullDisplay),
            approvals: std::sync::Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: std::sync::Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, submission: &str, text: &str) -> TurnRequest {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let spec = VerifySpec {
            mode: VerifyMode::Command,
            command: argv,
            cwd: self.workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        };
        let payload = json!({
            "text": text,
            "verification": {
                "command": spec.command,
                "cwd": pet_kernel::paths::display_path(&spec.cwd),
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

    fn cuts(&self) -> Vec<pet_kernel::event::EventEnvelope> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == Category::ContextCompaction)
            .collect()
    }

    /// The cache projections this turn wrote: one per **dispatched** round request.
    fn projections(&self) -> Vec<pet_kernel::event::EventEnvelope> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == Category::ContextProjection)
            .collect()
    }
}

/// The fixture can walk the overflow path, and the cut it produces is the record the ACP
/// frames are built from.
#[tokio::test(flavor = "multi_thread")]
async fn a_rejected_prompt_really_compacts_the_turn() {
    let fixture = LoopFixture::new(
        "overflow-compacts",
        Script::new(vec![
            ScriptedTurn::fail_with(
                ProviderErrorClass::RequestRejected,
                WINDOW_REFUSAL.to_string(),
            ),
            // The compaction asks the model for its summary before the cut is recorded, so
            // the next turn of the script is that answer; a real endpoint's would be this.
            ScriptedTurn::text(SUMMARY_ANSWER),
            ScriptedTurn::text("answered after the cut"),
        ])
        .with_limits(ROOMY_WINDOW),
    );
    seed_turns(&fixture.store, fixture.epoch, 8);
    assert!(fixture.cuts().is_empty(), "the seed holds no cut");
    // The seed fits the window it is given, so nothing before the turn asks for a cut: the
    // cut asserted below cannot be the size path waking up early.
    assert_eq!(fixture.provider.call_count(), 0, "no model call yet");

    let report = fixture
        .runner()
        .run_turn(
            fixture.request("submission:overflow", "summarise what we have so far"),
            fixture.control(),
        )
        .await
        .expect("the rejection is recovered, not raised");

    let cuts = fixture.cuts();
    assert_eq!(
        cuts.len(),
        1,
        "a `RequestRejected` naming the window is the one class that compacts: {cuts:?}"
    );
    let cut = &cuts[0];
    assert_eq!(
        cut.payload["reason"],
        json!("budget"),
        "the cut is the shrink the refusal asked for: {:?}",
        cut.payload
    );
    let range = &cut.payload["eventRange"];
    assert!(
        range["fromSequence"].as_u64().unwrap_or(0) >= 1
            && range["toSequence"].as_u64().unwrap_or(0)
                >= range["fromSequence"].as_u64().unwrap_or(1),
        "the record states the range it folded: {range}"
    );
    let digest = cut.payload["summaryRef"]["digest"]
        .as_str()
        .expect("the cut names its summary blob");
    let document: Value = serde_json::from_slice(&fixture.store.get_blob(digest).expect("blob"))
        .expect("the summary document is JSON");
    assert!(
        document["text"]
            .as_str()
            .map(|text| text.len() > 20)
            .unwrap_or(false),
        "the summary the ACP frame will show is the document's own text: {document}"
    );
    // The summary is the script's own answer, adopted: proof the recovery really asked the
    // model to summarise instead of folding a document this test never saw.
    assert!(
        document["text"]
            .as_str()
            .unwrap_or_default()
            .contains("the acceptance check was never run"),
        "the cut summarises with the model's answer, not a placeholder: {document}"
    );
    // Three calls, and the middle one is the summary: the rejection did not merely end the
    // turn, it bought a fold and a second attempt. The third is the answer rather than a
    // second `Planner` because this turn's plan was already made — the loop re-asks the same
    // question and takes the reply as the turn's answer.
    let kinds: Vec<RequestKind> = report
        .request_usage
        .iter()
        .map(|row| row.request_kind)
        .collect();
    assert_eq!(
        kinds,
        vec![
            RequestKind::Planner,
            RequestKind::Compaction,
            RequestKind::Answer
        ],
        "the rejection is answered with a summary request, then the question again"
    );
    assert_eq!(
        report.answer, "answered after the cut",
        "the turn recovers and answers"
    );

    // The refusal compacts and re-asks **inside one turn**, so the recovery request inherits an
    // assembly the endpoint never saw. It may not name that assembly as a comparison point: a
    // prefix claim against a prompt nobody sent is the phantom baseline the guard exists to
    // avoid, and a record that states `baselineSource=none` while carrying an assertion says a
    // comparison happened that could not have happened — this path used to write exactly that,
    // and the event gate then refused the turn's own record.
    let projections = fixture.projections();
    assert_eq!(
        projections.len(),
        1,
        "only the recovered request reached the wire: {projections:?}"
    );
    let recovery = &projections[0];
    assert_eq!(
        recovery.payload["baselineSource"],
        json!("none"),
        "the attempt it recovered from never reached the wire, so there is nothing to compare          against: {:?}",
        recovery.payload
    );
    assert!(
        recovery.payload["assertion"].is_null(),
        "a request that compared against nothing may not carry a verdict: {:?}",
        recovery.payload
    );
    fixture.cleanup();
}

/// The negative control, and the reason `fail_with` had to exist: the same sentence under
/// the class a bare `fail` produces never reaches the overflow path at all.
#[tokio::test(flavor = "multi_thread")]
async fn the_same_sentence_under_the_internal_class_does_not_compact() {
    let fixture = LoopFixture::new(
        "internal-does-not-compact",
        // `failing` is the old affordance: message kept, class `Internal`.
        Script::new(vec![ScriptedTurn::failing(WINDOW_REFUSAL)]).with_limits(ROOMY_WINDOW),
    );
    seed_turns(&fixture.store, fixture.epoch, 8);
    let before = fixture.cuts().len();

    let report = fixture
        .runner()
        .run_turn(
            fixture.request("submission:internal", "summarise what we have so far"),
            fixture.control(),
        )
        .await
        .expect("a failed turn is reported, not raised");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "an `Internal` failure still fails the turn: {report:?}"
    );
    assert_eq!(
        fixture.cuts().len(),
        before,
        "no cut is written for a class the classifier never reads as an overrun"
    );
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "nothing was re-sent and nothing was summarised: one request, one verdict. A second \
         call here would be the size path folding, and the positive test's cut would then \
         not be attributable to its class"
    );
    assert_eq!(report.answer, "", "the turn never produced an answer");
    fixture.cleanup();
}

// ===========================================================================
// Part 2-4 — the gateway, over its own wire, in its own process
// ===========================================================================

/// The window the gateway declares for parts 2-4.
///
/// Small enough that the bulky prompts below outgrow it within a handful of turns, and no
/// smaller: a window under the tool set's own cost cannot hold a conversation at all, and a
/// refused conversation would test the refusal instead of a cut.
const WINDOW: u64 = 9_000;
const OUTPUT: u64 = 400;

/// How many prompts one run sends. After the last one the run is over, so a cut that arrives
/// on any of them is what the assertions below look for.
const PROMPTS: usize = 6;

/// How many bytes of body one prompt carries: ~1 800 tokens, so four or five of them plus
/// the answers no longer fit [`WINDOW`].
const PROMPT_BYTES: usize = 7_200;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-acp-compaction-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("temp dir");
    dir
}

fn write_script(root: &Path, turns: Vec<ScriptedTurn>) -> PathBuf {
    let path = root.join("script.json");
    std::fs::write(&path, Script::new(turns).to_json()).expect("script file");
    path
}

struct Client {
    child: Child,
    stdin: ChildStdin,
    lines: Receiver<String>,
    /// Every frame that was not the reply being awaited, in arrival order.
    seen: Vec<Value>,
    next_id: u64,
}

impl Client {
    fn spawn(root: &Path, script: &Path) -> Client {
        let mut child = Command::new(binary())
            .arg("acp")
            .arg("--stdio")
            .arg("--root")
            .arg(root)
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--script")
            .arg(script)
            .arg("--approval")
            .arg("allow")
            // The window this run declares. Without it the scripted model's 131k default
            // would hold all six prompts and nothing would ever be cut.
            .arg("--context-window")
            .arg(WINDOW.to_string())
            .arg("--max-output-tokens")
            .arg(OUTPUT.to_string())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(root.join("gateway.err")).expect("stderr file"),
            ))
            .spawn()
            .expect("the gateway starts");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
        let (line_tx, lines) = channel();
        std::thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines() {
                match line {
                    Ok(line) if !line.trim().is_empty() => {
                        if line_tx.send(line).is_err() {
                            break;
                        }
                    }
                    Ok(_) => {}
                    Err(_) => break,
                }
            }
        });
        Client {
            child,
            stdin,
            lines,
            seen: Vec::new(),
            next_id: 1,
        }
    }

    fn send(&mut self, message: Value) {
        let mut line = message.to_string();
        line.push('\n');
        self.stdin
            .write_all(line.as_bytes())
            .expect("the gateway is still reading");
        self.stdin.flush().expect("flush");
    }

    fn await_response(&mut self, id: u64) -> Value {
        loop {
            let line = match self.lines.recv_timeout(Duration::from_secs(120)) {
                Ok(line) => line,
                Err(error) => panic!("no reply for id {id} ({error})"),
            };
            let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
            if message.get("id") == Some(&json!(id)) && message.get("method").is_none() {
                return message;
            }
            self.seen.push(message);
        }
    }

    fn request(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        self.await_response(id)
    }

    /// `initialize` with the compaction capability stated or withheld, then `session/new`.
    ///
    /// The capability is the variable under test, so it is spelled out at the call site
    /// instead of being a constant of this client.
    fn handshake(&mut self, compaction: bool) -> String {
        let mut capabilities = json!({
            "fs": {"readTextFile": false, "writeTextFile": false},
            "terminal": false,
        });
        if compaction {
            // ACP's own place for it: `session.compaction` is declared as an object, and
            // only a declared object means "I can present these updates".
            capabilities["session"] = json!({"compaction": {}});
        }
        let init = self.request(
            "initialize",
            json!({"protocolVersion": 1, "clientCapabilities": capabilities}),
        );
        assert_eq!(init["result"]["protocolVersion"], json!(1), "{init}");
        let session = self.request("session/new", json!({"cwd": ".", "mcpServers": []}));
        session["result"]["sessionId"]
            .as_str()
            .expect("a session id")
            .to_string()
    }

    /// Every `session/update` this client received for one session, in arrival order.
    fn frames(&self, session: &str) -> Vec<Value> {
        self.seen
            .iter()
            .filter(|message| {
                message.get("method").and_then(Value::as_str) == Some("session/update")
                    && message["params"]["sessionId"] == json!(session)
            })
            .map(|message| message["params"]["update"].clone())
            .collect()
    }

    fn frames_of(frames: &[Value], kind: &str) -> Vec<Value> {
        frames
            .iter()
            .filter(|update| update["sessionUpdate"] == json!(kind))
            .cloned()
            .collect()
    }

    fn text_of(updates: &[Value]) -> String {
        let mut text = String::new();
        for update in updates {
            if let Value::Object(block) = &update["content"] {
                if let Some(chunk) = block.get("text").and_then(Value::as_str) {
                    text.push_str(chunk);
                }
            }
        }
        text
    }

    /// The `sessionUpdate` kinds of a frame list, in order: the shape every ordering
    /// assertion here is written against.
    fn kinds(frames: &[Value]) -> Vec<String> {
        frames
            .iter()
            .map(|update| {
                update["sessionUpdate"]
                    .as_str()
                    .unwrap_or("<no sessionUpdate>")
                    .to_string()
            })
            .collect()
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// The body of prompt `seed`: distinct text, [`PROMPT_BYTES`] long.
fn bulky_prompt(seed: usize) -> String {
    format!("prompt {seed}: ")
        + &"the same sentence repeated to fill the window. "
            .repeat(PROMPT_BYTES / "the same sentence repeated to fill the window. ".len())
}

/// Sends [`PROMPTS`] prompts and hands back each turn's own frames, in order.
///
/// Per-turn slices are what makes "the cut is the first thing this turn announced" an
/// assertion instead of a guess about a cumulative list. Each turn's reply is kept too: its
/// `modelCalls` count is how many requests that turn made, which is the only stated fact that
/// says where in the script a compaction's own summary request sits.
fn prompt_all(client: &mut Client, session: &str) -> (Vec<Vec<Value>>, Vec<u64>) {
    let mut turns = Vec::new();
    let mut requests = Vec::new();
    for turn in 0..PROMPTS {
        let before = client.frames(session).len();
        let reply = client.request(
            "session/prompt",
            json!({
                "sessionId": session,
                "prompt": [{"type": "text", "text": bulky_prompt(turn)}],
                "_meta": {"submissionId": format!("acp-compaction-{turn}")},
            }),
        );
        assert_eq!(
            reply["result"]["stopReason"],
            json!("end_turn"),
            "prompt {turn} runs to a completion: {reply}"
        );
        requests.push(
            reply["result"]["_meta"]["modelCalls"]
                .as_u64()
                .unwrap_or_else(|| panic!("the reply states how many requests it made: {reply}")),
        );
        let frames = client.frames(session);
        assert!(
            frames.len() > before,
            "prompt {turn} said something on the wire"
        );
        turns.push(frames[before..].to_vec());
    }
    (turns, requests)
}

/// The shape every `compaction_update` must have, whoever it is sent to.
///
/// Stated once because the live frame and the replayed frame are the same fact: a client
/// that reconnects patches the entity its `compactionId` names, so the id and the range must
/// survive the restart unchanged.
fn assert_well_formed_cut(cut: &Value) {
    assert_eq!(
        cut["compactionId"].as_str().map(str::is_empty),
        Some(false),
        "ACP addresses a compaction by id: {cut}"
    );
    assert_eq!(cut["status"], json!("completed"), "{cut}");
    let summary = cut["summary"]
        .as_array()
        .unwrap_or_else(|| panic!("a completed cut states its summary: {cut}"));
    assert!(
        summary[0]["text"].as_str().map(str::len).unwrap_or(0) > 20,
        "the summary is the document's text, not a placeholder: {cut}"
    );
    let range = &cut["_meta"]["eventRange"];
    let from = range["fromSequence"].as_u64().expect("fromSequence");
    let to = range["toSequence"].as_u64().expect("toSequence");
    assert!(
        from >= 1 && to >= from,
        "the cut names what it folded: {cut}"
    );
    assert!(
        cut["_meta"]["turnId"].is_string(),
        "the cut is attributable to the turn that made it: {cut}"
    );
}

/// A run of the gateway, over its own wire and in its own process.
struct Run {
    root: PathBuf,
    script: PathBuf,
    session: String,
    /// Each turn's frames, in arrival order.
    turns: Vec<Vec<Value>>,
    /// Each turn's own `modelCalls`: how many requests it made, in prompt order.
    requests: Vec<u64>,
}

impl Run {
    /// The same conversation, run twice with and without the capability.
    ///
    /// The premise ("this conversation really compacted") is deliberately **not** checked
    /// here: a client that withheld the capability is sent no `compaction_update` at all, so
    /// frames cannot tell that test whether a cut happened — it would fail the premise for
    /// doing exactly what it asserts. Each test proves the premise from the evidence it is
    /// allowed to see, through [`Run::cuts_a_client_could_see`] or the `_meta` of a
    /// `session/load`.
    fn drive(label: &str, compaction: bool) -> Run {
        Run::drive_with(
            label,
            compaction,
            vec![ScriptedTurn::text("the answer to that")],
        )
    }

    /// The same conversation, with the model's own words stated by the caller.
    fn drive_with(label: &str, compaction: bool, turns: Vec<ScriptedTurn>) -> Run {
        let root = temp_dir(label);
        let script = write_script(&root, turns);
        let mut client = Client::spawn(&root, &script);
        let session = client.handshake(compaction);
        let (turns, requests) = prompt_all(&mut client, &session);
        Run {
            root,
            script,
            session,
            turns,
            requests,
        }
    }

    /// The scripted calls this run spent writing a cut's summary, in call order.
    ///
    /// `modelCalls` is the gateway's own statement of how many requests a turn made, and the
    /// cut is decided *before* the request that carries it goes out — so a turn that made two
    /// requests spent the first on the summary and the second on the question asked again.
    /// Nothing here guesses at the text: it is the position the script gave each call.
    fn summarising_calls(&self) -> Vec<String> {
        let mut marked = Vec::new();
        let mut next_call = 0usize;
        for (index, calls) in self.requests.iter().enumerate() {
            assert!(
                *calls <= 2,
                "turn {index} made {calls} requests; this scenario spends at most one extra on \
                 a cut, so a third would make the attribution below a guess"
            );
            if *calls == 2 {
                marked.push(marker(next_call));
            }
            next_call += *calls as usize;
        }
        marked
    }

    /// Every `compaction_update` this run's client was sent, in arrival order.
    ///
    /// Panics unless there is at least one: these are the frames the assertions below are
    /// about, and an empty list would let every one of them pass without testing anything.
    fn cuts_a_client_could_see(&self) -> Vec<Value> {
        let all: Vec<Value> = self.turns.iter().flatten().cloned().collect();
        let cuts = Client::frames_of(&all, "compaction_update");
        assert!(
            !cuts.is_empty(),
            "{} prompts of ~{} tokens against a {} window produced no cut at all, so every \
             assertion about a cut would pass vacuously. Frames per turn: {:?}",
            PROMPTS,
            PROMPT_BYTES / 4,
            WINDOW,
            self.turns
                .iter()
                .map(|turn| Client::kinds(turn))
                .collect::<Vec<_>>()
        );
        cuts
    }

    fn cleanup(self) {
        let _ = std::fs::remove_dir_all(self.root);
    }
}

// -- 2. live: a client that asked is told -------------------------------------

#[test]
fn a_cut_reaches_a_client_that_advertised_compaction() {
    let run = Run::drive("live-advertised", true);

    // Every cut this conversation made, each announced once. The conversation really does
    // cross the window more than once (a cut folds history, it does not prevent the next
    // one), so the count is not pinned to one: what is pinned is that no cut is announced
    // twice and none is announced zero times.
    let cuts = run.cuts_a_client_could_see();
    let mut ids: Vec<&str> = cuts
        .iter()
        .map(|cut| cut["compactionId"].as_str().unwrap_or("<no id>"))
        .collect();
    let announced = ids.len();
    ids.sort_unstable();
    ids.dedup();
    assert_eq!(
        ids.len(),
        announced,
        "two frames for one compaction would be a duplicate the protocol forbids: {ids:?}"
    );
    for cut in &cuts {
        assert_well_formed_cut(cut);
        assert_eq!(
            cut["_meta"]["reason"],
            json!("budget"),
            "the history outgrew the declared window: {cut}"
        );
    }

    // **Where** each frame sits in its turn. Not "first": the cut is recorded after the
    // summary request has been answered, and that request's text is streamed to the client
    // as `agent_message_chunk` frames before the record is written, so a turn that cuts
    // looks like `[answer chunks][compaction_update][answer chunks]`. What must hold is that
    // the cut does not *end* the turn: the turn that chose it goes on to answer.
    let mut turns_with_a_cut = 0;
    for (index, turn) in run.turns.iter().enumerate() {
        let kinds = Client::kinds(turn);
        let here = kinds
            .iter()
            .filter(|kind| *kind == "compaction_update")
            .count();
        assert!(
            here <= 1,
            "turn {index} announces {here} cuts; one turn folds once here: {kinds:?}"
        );
        if here == 0 {
            continue;
        }
        turns_with_a_cut += 1;
        let at = kinds
            .iter()
            .position(|kind| kind == "compaction_update")
            .expect("counted above");
        assert!(
            at + 1 < kinds.len(),
            "the cut is not the last thing turn {index} says: {kinds:?}"
        );
        let after = Client::text_of(&turn[at + 1..]);
        assert!(
            after.contains("the answer to that"),
            "turn {index} answers after its cut: {kinds:?}"
        );
    }
    assert!(
        turns_with_a_cut >= 1,
        "at least one turn chose a cut, which is what the loop above asserted about"
    );
    run.cleanup();
}

// -- 3. a client that never asked is never told ------------------------------

#[test]
fn a_client_that_did_not_advertise_compaction_is_sent_no_compaction_update() {
    // The same conversation, the same window, the same prompts — only the advertised
    // capability differs, so a frame on this side would be a frame the protocol forbids.
    let run = Run::drive("live-silent", false);
    let all: Vec<Value> = run.turns.iter().flatten().cloned().collect();
    assert_eq!(
        Client::frames_of(&all, "compaction_update"),
        Vec::<Value>::new(),
        "ACP says these frames may only go to a client that advertised the capability; \
         this one did not. Frames seen: {:?}",
        Client::kinds(&all)
    );

    // The silence must be this gateway's choice and not an empty history, and the evidence
    // for that cannot be this client's frames: a separate process reads the same log back
    // and reports how many cuts it held. (Its `session/new` names the same session id — the
    // id is a per-process counter and both processes are the first to open one here — so
    // the load below reads the very log the silent run wrote.)
    let mut client = Client::spawn(&run.root, &run.script);
    let _ = client.handshake(false);
    let loaded = client.request("session/load", json!({"sessionId": run.session}));
    // `LoadSessionResponse` declares `modes`, `configOptions` and `_meta` — no session id, for
    // the session is the client's own statement in the request. The reply is held to the shape
    // the schema declares, and the frames read back below are what show this load replayed the
    // session the run wrote.
    let result = loaded["result"]
        .as_object()
        .unwrap_or_else(|| panic!("the load was answered: {loaded}"));
    for key in result.keys() {
        assert!(
            ["modes", "configOptions", "_meta"].contains(&key.as_str()),
            "`{key}` is not a key `LoadSessionResponse` declares: {loaded}"
        );
    }
    assert_eq!(
        loaded["result"]["_meta"]["replayed"],
        json!(true),
        "this log holds the conversation, so the reply says history was sent: {loaded}"
    );
    let cuts_in_the_log = loaded["result"]["_meta"]["cuts"]
        .as_u64()
        .unwrap_or_else(|| panic!("the reply counts the cuts it read: {loaded}"));
    assert!(
        cuts_in_the_log >= 1,
        "the same prompts compacted in test 2, so this log must hold a cut too; without one \
         the silence asserted above proves nothing: {loaded}"
    );
    assert_eq!(
        loaded["result"]["_meta"]["compactions"],
        json!(0),
        "and nothing was sent to a client that did not advertise: {loaded}"
    );
    let replayed = client.frames(&run.session);
    assert_eq!(
        Client::frames_of(&replayed, "compaction_update"),
        Vec::<Value>::new(),
        "not on the replay path either: {:?}",
        Client::kinds(&replayed)
    );
    assert!(
        replayed
            .iter()
            .any(|update| update["sessionUpdate"] == json!("user_message_chunk")),
        "the conversation itself still replays: {:?}",
        Client::kinds(&replayed)
    );
    drop(client);
    run.cleanup();
}

// -- 4. a reconnect reads the same cuts in the same places -------------------

#[test]
fn a_reconnect_replays_the_cut_where_it_sits_in_the_log() {
    let run = Run::drive("replay-position", true);
    let live = run.cuts_a_client_could_see();

    // A new process: the one that wrote the history is gone, so the only thing left to
    // project from is the log.
    let mut client = Client::spawn(&run.root, &run.script);
    let _ = client.handshake(true);
    let loaded = client.request("session/load", json!({"sessionId": run.session}));
    let cuts_in_the_log = loaded["result"]["_meta"]["cuts"]
        .as_u64()
        .unwrap_or_else(|| panic!("the reply counts the cuts it read: {loaded}"));
    assert!(
        cuts_in_the_log >= 1,
        "the live run cut the history, so the log holds a cut: {loaded}"
    );
    assert_eq!(
        loaded["result"]["_meta"]["compactions"],
        json!(cuts_in_the_log),
        "every cut in the replayed range is sent, none dropped and none invented: {loaded}"
    );

    let replayed = client.frames(&run.session);
    let kinds = Client::kinds(&replayed);
    // The body frames mark themselves as replays; the `compaction_update` frames do not, and
    // that is the point — they are built by the very constructor the live path uses, so a
    // reconnected client patches the entity it already holds instead of receiving a second
    // dialect of the same fact. Shape identity is asserted below instead of an exception
    // being quietly allowed.
    let body: Vec<&Value> = replayed
        .iter()
        .filter(|update| update["sessionUpdate"] != json!("compaction_update"))
        .collect();
    assert_eq!(
        body.len() + Client::frames_of(&replayed, "compaction_update").len(),
        replayed.len(),
        "every replayed frame is either a body frame or a cut: {kinds:?}"
    );
    assert!(
        body.iter()
            .all(|update| update["_meta"]["replayed"] == json!(true)),
        "every replayed body frame says it is a replay: {kinds:?}"
    );

    let cuts = Client::frames_of(&replayed, "compaction_update");
    assert_eq!(
        cuts.len() as u64,
        cuts_in_the_log,
        "exactly the cuts the log held are replayed: {kinds:?}"
    );
    // The same entities, in the same order, not a second set of them: a client that keeps
    // its state across the reconnect patches the compactions it already knows.
    let live_ids: Vec<&str> = live
        .iter()
        .map(|cut| cut["compactionId"].as_str().unwrap_or("<no id>"))
        .collect();
    let replayed_ids: Vec<&str> = cuts
        .iter()
        .map(|cut| cut["compactionId"].as_str().unwrap_or("<no id>"))
        .collect();
    assert_eq!(
        replayed_ids, live_ids,
        "the replay announces the same compactions, in the order they happened"
    );
    for cut in &cuts {
        assert_well_formed_cut(cut);
    }
    for (index, cut) in cuts.iter().enumerate() {
        let live_cut = &live[index];
        assert_eq!(
            cut["_meta"]["eventRange"], live_cut["_meta"]["eventRange"],
            "cut {index} names the same range it named live"
        );
        assert_eq!(cut["_meta"]["turnId"], live_cut["_meta"]["turnId"]);
        // Same shape, key for key: the replayed frame is the live frame, not a lookalike.
        let mut replayed_keys: Vec<&String> = cut["_meta"]
            .as_object()
            .expect("_meta is an object")
            .keys()
            .collect();
        let mut live_keys: Vec<&String> = live_cut["_meta"]
            .as_object()
            .expect("_meta is an object")
            .keys()
            .collect();
        replayed_keys.sort();
        live_keys.sort();
        assert_eq!(
            replayed_keys, live_keys,
            "cut {index} is built by the same constructor as the live one"
        );
    }

    // **Position**, which is the whole point of this part: in log order, every cut sits
    // between the person's message and the answer of the turn that chose it — the turn
    // writes the user record before it compacts, and the model message after. Not at the
    // head of the transcript, and not after the answer it belongs to.
    let positions: Vec<usize> = kinds
        .iter()
        .enumerate()
        .filter(|(_, kind)| *kind == "compaction_update")
        .map(|(index, _)| index)
        .collect();
    assert_eq!(
        positions.len(),
        cuts.len(),
        "one position per cut: {kinds:?}"
    );
    for (index, at) in positions.iter().copied().enumerate() {
        assert!(
            at > 0,
            "cut {index} is never the first replayed record: the history it folds came first: \
             {kinds:?}"
        );
        assert_eq!(
            kinds[at - 1],
            "user_message_chunk",
            "the record before cut {index} is the message whose turn chose it: {kinds:?}"
        );
        assert_eq!(
            kinds[at + 1],
            "agent_message_chunk",
            "and the record after it is that turn's answer: {kinds:?}"
        );
        // The neighbours' own sequence numbers say the same thing independently of the
        // frame kinds: the message before the cut was written before the answer after it.
        let before = replayed[at - 1]["_meta"]["sequence"]
            .as_u64()
            .expect("a sequence");
        let after = replayed[at + 1]["_meta"]["sequence"]
            .as_u64()
            .expect("a sequence");
        assert!(
            before < after,
            "cut {index} is replayed in log order: {before} then {after}"
        );
    }

    drop(client);
    run.cleanup();
}

// ===========================================================================
// Part 5 — a summariser's words are not the agent's message
// ===========================================================================
//
// A compaction asks the model to write the cut's summary, and that request is not the agent
// answering anyone. It used to reach the client as `agent_message_chunk` all the same, because
// nothing on the display channel said which request wrote the text (measured on a
// three-prompt ACP session: 27 live chunks for 6 published messages — 3 summaries x 3 chunks
// on top of the 6 answers). ACP names the situation itself — `compaction_summary_chunk`,
// addressed by the same `compactionId` as the cut — so the words travel there under the same
// capability switch, and the answer channel carries only answers.

/// How many distinct scripted replies the marker script holds.
///
/// One per model call, because these tests judge a *text*: if a later call repeated an earlier
/// one, an answer and a summary would share words and "the summariser's text never appeared as
/// an answer" could not be decided. The scripted provider repeats its last turn once exhausted,
/// so this is set well above the calls one run makes.
const SCRIPTED_CALLS: usize = 60;

/// The marker call `n` writes: a token no other call uses, short enough that a summary's
/// per-item clamp cannot shorten it away.
fn marker(n: usize) -> String {
    format!("marker-{n:03}")
}

/// Call `n`'s own words, in the shape `pet_context::adopt_semantic_summary` accepts.
fn call_text(n: usize) -> String {
    format!(
        r#"{{"unfinished":["{} was never re-checked after the cut"],"facts":[],"decisions":[]}}"#,
        marker(n)
    )
}

/// A script whose every call says something different.
fn marker_script() -> Vec<ScriptedTurn> {
    (0..SCRIPTED_CALLS)
        .map(|n| ScriptedTurn::text(&call_text(n)))
        .collect()
}

/// The live assistant messages of a run: one entry per `messageId`, its chunks joined.
///
/// Grouping is ACP's own unit (`ContentChunk.messageId`), not a guess: chunks that share an
/// id are one message to the client, so that is what must line up with the durable log.
fn live_messages(frames: &[Value]) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    for update in Client::frames_of(frames, "agent_message_chunk") {
        let id = update["messageId"].as_str().unwrap_or_default().to_string();
        let text = update["content"]["text"].as_str().unwrap_or_default();
        match out.iter_mut().find(|(seen, _)| *seen == id) {
            Some((_, joined)) => joined.push_str(text),
            None => out.push((id, text.to_string())),
        }
    }
    out
}

/// The assistant messages this session's own log holds, read back by a second process.
///
/// The gateway is asked for the replayed transcript rather than the store being read here:
/// what a reconnecting client would be shown is the statement this comparison is against.
fn durable_messages(run: &Run) -> Vec<String> {
    let mut client = Client::spawn(&run.root, &run.script);
    let _ = client.handshake(true);
    let loaded = client.request("session/load", json!({"sessionId": run.session}));
    // No session id in the reply: `LoadSessionResponse` declares none. The count it does state
    // is what ties the replay to the session the run wrote — it must be the number of body
    // frames that arrived under that session id, and a load that replayed anything else would
    // land its frames elsewhere and leave this number claiming a transcript nobody was sent.
    let frames = client.frames(&run.session);
    let bodies = frames
        .iter()
        .filter(|update| {
            matches!(
                update["sessionUpdate"].as_str(),
                Some("user_message_chunk") | Some("agent_message_chunk")
            )
        })
        .count();
    assert_eq!(
        loaded["result"]["_meta"]["messages"]
            .as_u64()
            .unwrap_or(u64::MAX) as usize,
        bodies,
        "the load replays the session the run wrote: {loaded}"
    );
    let texts: Vec<String> = Client::frames_of(&frames, "agent_message_chunk")
        .iter()
        .map(|update| {
            update["content"]["text"]
                .as_str()
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    drop(client);
    texts
}

// -- 1. the summariser's text is not on the answer channel ---------------------

#[test]
fn the_summary_the_model_wrote_is_never_sent_as_an_assistant_message() {
    let run = Run::drive_with("summary-not-a-message", true, marker_script());
    let all: Vec<Value> = run.turns.iter().flatten().cloned().collect();
    let cuts = run.cuts_a_client_could_see();

    // Which scripted calls were summaries is not read off any text — a cut's summary *quotes*
    // the conversation it folded, so "this phrase is in the summary" would say nothing about
    // who wrote it. It comes from `modelCalls`, the requests each turn stated it made.
    let summarised = run.summarising_calls();
    assert_eq!(
        summarised.len(),
        cuts.len(),
        "one summary request per cut, which is the fact the attribution rests on: \
         {summarised:?} vs {cuts:?}"
    );

    let mut leaks: Vec<String> = Vec::new();
    for (message_id, text) in live_messages(&all) {
        for call in &summarised {
            if text.contains(call.as_str()) {
                leaks.push(format!(
                    "agent_message_chunk {message_id} carries the summary request's own words \
                     {call}: {text}"
                ));
            }
        }
    }
    for update in Client::frames_of(&all, "agent_thought_chunk") {
        let text = update["content"]["text"].as_str().unwrap_or_default();
        for call in &summarised {
            if text.contains(call.as_str()) {
                leaks.push(format!(
                    "agent_thought_chunk carries the summary request's own words {call}: {text}"
                ));
            }
        }
    }
    assert!(
        leaks.is_empty(),
        "the summariser's own words reached the client as something the agent said. A cut's \
         summary belongs to the cut, not to the conversation: {leaks:#?}"
    );
    run.cleanup();
}

// -- 2. the chunk and the update name one compaction --------------------------

#[test]
fn a_summary_chunk_shares_its_compaction_id_with_the_update() {
    let run = Run::drive_with("summary-chunk-id", true, marker_script());
    let all: Vec<Value> = run.turns.iter().flatten().cloned().collect();
    let cuts = run.cuts_a_client_could_see();
    let chunks = Client::frames_of(&all, "compaction_summary_chunk");
    assert_eq!(
        chunks.len(),
        cuts.len(),
        "one chunk per cut for a client that advertised the capability — a summary dropped \
         instead of attributed is the same defect wearing different clothes. cuts: {cuts:?}, \
         chunks: {chunks:?}"
    );
    for cut in &cuts {
        let id = cut["compactionId"]
            .as_str()
            .expect("ACP addresses a cut by id");
        let mine: Vec<&Value> = chunks
            .iter()
            .filter(|chunk| chunk["compactionId"] == json!(id))
            .collect();
        assert_eq!(
            mine.len(),
            1,
            "cut {id} owns exactly one chunk, so its text cannot be filed under a second \
             entity: {chunks:?}"
        );
        let content = &mine[0]["content"];
        assert_eq!(
            content["type"],
            json!("text"),
            "the chunk is one content block, as the schema states: {content}"
        );
        assert_eq!(
            content["text"], cut["summary"][0]["text"],
            "the chunk carries the cut's own summary, not a lookalike: {content}"
        );
        assert_eq!(
            mine[0]["_meta"]["turnId"], cut["_meta"]["turnId"],
            "and it is attributable to the same turn as the cut: {mine:?}"
        );
    }
    run.cleanup();
}

// -- 3. a client that never asked is sent neither ----------------------------

#[test]
fn a_client_that_did_not_advertise_compaction_is_sent_no_summary_chunk_either() {
    let run = Run::drive_with("summary-silent", false, marker_script());
    let all: Vec<Value> = run.turns.iter().flatten().cloned().collect();
    assert_eq!(
        Client::frames_of(&all, "compaction_summary_chunk"),
        Vec::<Value>::new(),
        "ACP says this frame may only go to a client that advertised `session.compaction`: {:?}",
        Client::kinds(&all)
    );
    assert_eq!(
        Client::frames_of(&all, "compaction_update"),
        Vec::<Value>::new(),
        "nor the update it belongs to: {:?}",
        Client::kinds(&all)
    );

    // The silence has to be this gateway's choice and not an empty log: a second process reads
    // the same history back, says how many cuts it held, and is sent neither frame either.
    let mut client = Client::spawn(&run.root, &run.script);
    let _ = client.handshake(false);
    let loaded = client.request("session/load", json!({"sessionId": run.session}));
    let cuts_in_the_log = loaded["result"]["_meta"]["cuts"]
        .as_u64()
        .unwrap_or_else(|| panic!("the reply counts the cuts it read: {loaded}"));
    assert!(
        cuts_in_the_log >= 1,
        "the same prompts compacted in the other tests, so this log holds a cut too; without \
         one the silence asserted above would prove nothing: {loaded}"
    );
    assert_eq!(
        loaded["result"]["_meta"]["compactions"],
        json!(0),
        "and nothing was sent to a client that did not advertise: {loaded}"
    );
    let replayed = client.frames(&run.session);
    assert_eq!(
        Client::frames_of(&replayed, "compaction_summary_chunk"),
        Vec::<Value>::new(),
        "not on the replay path either: {:?}",
        Client::kinds(&replayed)
    );
    assert_eq!(
        Client::frames_of(&replayed, "compaction_update"),
        Vec::<Value>::new(),
        "and not the update the chunk belonged to: {:?}",
        Client::kinds(&replayed)
    );
    drop(client);
    run.cleanup();
}

// -- 4. the answer channel still carries the answers -------------------------

#[test]
fn a_real_answer_is_still_an_agent_message_chunk() {
    let run = Run::drive_with("summary-answers-stream", true, marker_script());
    let all: Vec<Value> = run.turns.iter().flatten().cloned().collect();
    let mut live: Vec<String> = live_messages(&all)
        .into_iter()
        .map(|(_, text)| text)
        .collect();
    let mut durable = durable_messages(&run);
    live.sort_unstable();
    durable.sort_unstable();
    assert_eq!(
        live, durable,
        "the wire said exactly what the log published, once each: suppressing a summary must \
         not suppress an answer, and no text the log never held may travel as one"
    );
    assert!(!live.is_empty(), "the run answered at all");
    for (index, turn) in run.turns.iter().enumerate() {
        assert!(
            turn.iter()
                .any(|update| update["sessionUpdate"] == json!("agent_message_chunk")),
            "turn {index} still answers on the wire: {:?}",
            Client::kinds(turn)
        );
    }
    run.cleanup();
}
