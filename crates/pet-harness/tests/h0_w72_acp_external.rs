//! H0-W72 / ledger G3: an **external** ACP client drives a complete chain.
//!
//! Every earlier ACP test in this repository used a client written here, against the wire.
//! That proves the gateway answers *our* reading of the protocol. This file adds the thing
//! that was missing: a client built on the protocol's own published implementation —
//! `ClientSideConnection` from the ACP TypeScript package — driving
//! `pet-harness acp --stdio` through the whole chain, and the frames it sees have already
//! passed that package's zod schemas before this test looks at them.
//!
//! ## Two legs, one acceptance
//!
//! * **Leg A (external, gated on a precondition).** `tests/acp-external/client.mjs` speaks
//!   the protocol through the published SDK. Precondition: `node` on `PATH` and one of the
//!   SDK packages resolvable — either installed into `tests/acp-external/` (see the README
//!   there) or pointed at by `PET_ACP_SDK_DIR`. When the precondition is missing this leg
//!   says so in the test output and the in-repo leg below still covers the same surface.
//! * **Leg B (in-repo, always runs).** The same acceptance driven by a strict newline-JSON
//!   client written here, so the regression is checkable on a machine with no Node.
//!
//! What both legs pin, in the order a client meets it: `initialize` → `session/new` →
//! `session/prompt` with a tool call (`tool_call` pending → `tool_call_update` in_progress →
//! `tool_call_update` completed), a permission card whose `toolCallId` is the *same* id the
//! tool frames use, a cancel that closes a turn without killing the session, a second prompt
//! refused while one is in flight, unsupported methods refused out loud, `session/load`
//! replaying history after a restart without spending a model call, and a gateway that exits
//! when its client closes the pipe.
//!
//! ## Preconditions
//!
//! * `PET_ACP_SDK_DIR` (optional) — a `node_modules` directory holding
//!   `@agentclientprotocol/sdk` or `@zed-industries/agent-client-protocol`.
//! * No `serve` process is started and `profile:local` is never used: every leg runs its own
//!   root, its own workspace and `--profile profile:acp-external`.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_providers::{Script, ScriptedToolCall, ScriptedTurn};

// ---------------------------------------------------------------- scaffolding

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-harness-acp-external-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("temp dir");
    dir
}

fn write_script(root: &Path, name: &str, turns: Vec<ScriptedTurn>) -> PathBuf {
    let path = root.join(name);
    std::fs::write(&path, Script::new(turns).to_json()).expect("script file");
    path
}

fn write_call(path: &Path, content: &str) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".into(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(path),
            "content": content,
        }),
        delay_ms: None,
    }])
}

/// The five identity dimensions every approval must be attributable to. `Identity` also
/// carries an instance epoch and three optional scope ids; the five here are the ones a
/// responder has to name for an approval to belong to exactly one turn of one branch.
const IDENTITY_FIVE: [&str; 5] = [
    "profileId",
    "instanceId",
    "backendId",
    "sessionId",
    "branchId",
];

// ---------------------------------------------------------------- leg B: the wire client

/// A strict newline-JSON ACP client: one line out, one line in, nothing shared with the
/// gateway but the protocol.
struct Wire {
    child: Child,
    /// `Some` until the test closes it the way a client does when it is done.
    stdin: Option<ChildStdin>,
    lines: Receiver<String>,
    seen: Vec<Value>,
    next_id: u64,
}

impl Wire {
    fn spawn(root: &Path, script: &Path) -> Wire {
        let mut child = Command::new(binary())
            .arg("acp")
            .arg("--stdio")
            .arg("--root")
            .arg(root)
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--profile")
            .arg("profile:acp-external")
            .arg("--script")
            .arg(script)
            .args(["--approval", "ask"])
            .args(["--context-window", "32000", "--max-output-tokens", "4096"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("the gateway starts");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
        let (line_tx, lines) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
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
        let stderr = child.stderr.take().expect("stderr");
        std::thread::spawn(move || {
            for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                eprintln!("gateway: {line}");
            }
        });
        Wire {
            child,
            stdin: Some(stdin),
            lines,
            seen: Vec::new(),
            next_id: 1,
        }
    }

    fn send(&mut self, message: Value) {
        let mut line = message.to_string();
        line.push('\n');
        let stdin = self.stdin.as_mut().expect("the pipe is still open");
        stdin
            .write_all(line.as_bytes())
            .expect("the gateway is still reading");
        stdin.flush().expect("flush");
    }

    /// Closes the client end of the pipe: how an ACP client says goodbye.
    fn close_stdin(&mut self) {
        drop(self.stdin.take());
    }

    fn recv(&mut self, seconds: u64) -> Value {
        let line = self
            .lines
            .recv_timeout(Duration::from_secs(seconds))
            .unwrap_or_else(|error| panic!("the gateway said nothing ({error})"));
        let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
        self.seen.push(message.clone());
        message
    }

    /// Reads until the reply whose `id` matches, keeping everything else.
    fn await_response(&mut self, id: u64) -> Value {
        loop {
            let message = self.recv(60);
            if message.get("method").is_none() && message.get("id") == Some(&json!(id)) {
                return message;
            }
        }
    }

    /// Reads until a *request* from the gateway (a permission card) arrives.
    fn await_request(&mut self, method: &str) -> Value {
        loop {
            let message = self.recv(60);
            if message.get("method").and_then(Value::as_str) == Some(method) {
                return message;
            }
        }
    }

    fn request(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        self.await_response(id)
    }

    /// Sends a request and returns its id without waiting, so a notification can interrupt it.
    fn start(&mut self, method: &str, params: Value) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        id
    }

    fn notify(&mut self, method: &str, params: Value) {
        self.send(json!({"jsonrpc": "2.0", "method": method, "params": params}));
    }

    fn handshake(&mut self) -> String {
        let init = self.request(
            "initialize",
            json!({
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false},
                                       "terminal": false},
            }),
        );
        assert_eq!(
            init["result"]["protocolVersion"],
            json!(1),
            "the gateway negotiates one version and says which: {init}"
        );
        assert_eq!(
            init["result"]["agentCapabilities"]["loadSession"],
            json!(true)
        );
        assert_eq!(
            init["result"]["agentCapabilities"]["promptCapabilities"]["image"],
            json!(true),
            "the advertised capability matches what `session/prompt` carries: pictures are \
             accepted and forwarded (whether a model sees one is the provider's fact, §16.7)"
        );
        let session = self.request("session/new", json!({"cwd": ".", "mcpServers": []}));
        session["result"]["sessionId"]
            .as_str()
            .expect("a session id")
            .to_string()
    }

    fn prompt(&mut self, session: &str, submission: &str, text: &str) -> Value {
        self.request(
            "session/prompt",
            json!({
                "sessionId": session,
                "prompt": [{"type": "text", "text": text}],
                "_meta": {"submissionId": submission},
            }),
        )
    }

    fn updates(&self, session: &str) -> Vec<Value> {
        self.seen
            .iter()
            .filter(|message| {
                message.get("method").and_then(Value::as_str) == Some("session/update")
                    && message["params"]["sessionId"] == json!(session)
            })
            .map(|message| message["params"]["update"].clone())
            .collect()
    }

    fn of_kind(updates: &[Value], kind: &str) -> Vec<Value> {
        updates
            .iter()
            .filter(|update| update["sessionUpdate"] == json!(kind))
            .cloned()
            .collect()
    }

    fn text_of(updates: &[Value]) -> String {
        let mut text = String::new();
        for update in updates {
            match &update["content"] {
                Value::Object(block) => {
                    if let Some(chunk) = block.get("text").and_then(Value::as_str) {
                        text.push_str(chunk);
                    }
                }
                Value::Array(blocks) => {
                    for block in blocks {
                        if let Some(chunk) = block.pointer("/content/text").and_then(Value::as_str)
                        {
                            text.push_str(chunk);
                        }
                    }
                }
                _ => {}
            }
        }
        text
    }

    fn answer(&mut self, card: &Value, option_id: &str) {
        self.send(json!({
            "jsonrpc": "2.0",
            "id": card["id"].clone(),
            "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
        }));
    }

    /// ACP's own answer for "the turn was cancelled": the card is closed as `cancelled`.
    fn answer_cancelled(&mut self, card: &Value) {
        self.send(json!({
            "jsonrpc": "2.0",
            "id": card["id"].clone(),
            "result": {"outcome": {"outcome": "cancelled"}},
        }));
    }

    fn wait_for_exit(&mut self, limit: Duration) -> Option<i32> {
        let started = Instant::now();
        while started.elapsed() < limit {
            match self.child.try_wait() {
                Ok(Some(status)) => return Some(status.code().unwrap_or(-1)),
                Ok(None) => std::thread::sleep(Duration::from_millis(50)),
                Err(_) => return None,
            }
        }
        None
    }
}

impl Drop for Wire {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

// ---------------------------------------------------------------- leg A: the external client

/// The `node_modules` the external client resolves the ACP SDK from.
///
/// Order: the environment (so a machine can point anywhere), the tests directory itself
/// (install there and the test needs no environment at all), then this repo's evidence
/// tree, where the run recorded in the report installed it.
///
/// The retired `@zed-industries/agent-client-protocol` is still listed so a machine that has
/// only that one gets the client's own complaint (it needs 2.x: `compaction_update` and
/// `ContentChunk.messageId` were added after 0.4.5) instead of a silent skip.
fn sdk_dir() -> Option<PathBuf> {
    let mut candidates = Vec::new();
    if let Some(dir) = std::env::var_os("PET_ACP_SDK_DIR") {
        candidates.push(PathBuf::from(dir));
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    candidates.push(manifest.join("tests/acp-external/node_modules"));
    candidates.push(manifest.join("../../../../evidence/45/w72-acp-external/node_modules"));
    candidates.into_iter().find(|dir| {
        dir.join("@agentclientprotocol/sdk").is_dir()
            || dir.join("@zed-industries/agent-client-protocol").is_dir()
    })
}

fn node_available() -> bool {
    Command::new("node")
        .arg("--version")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

/// The external client's one precondition, stated once.
///
/// `None` means it was missing and the reason was printed: the caller decides whether that is
/// a skip (this file) or a failure. The skip is loud so a green run cannot be mistaken for
/// "the external leg ran".
fn external_precondition() -> Option<PathBuf> {
    let Some(sdk) = sdk_dir() else {
        eprintln!(
            "SKIP (external client): no ACP SDK found. Install one with\n  \
             cd crates/pet-harness/tests/acp-external && npm install @agentclientprotocol/sdk\n\
             or point PET_ACP_SDK_DIR at a node_modules that holds it."
        );
        return None;
    };
    if !node_available() {
        eprintln!("SKIP (external client): `node` is not on PATH");
        return None;
    }
    Some(sdk)
}

fn client_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/acp-external/client.mjs")
}

/// Where one run's report goes: inside its own root, so a run cannot read another's facts.
fn report_path(root: &Path) -> PathBuf {
    root.join("external-report.json")
}

/// The arguments every run needs, before the scenario's own.
fn external_args(root: &Path, script_a: &Path, script_b: Option<&Path>) -> Vec<String> {
    let mut args = vec![
        "--binary".to_string(),
        binary().display().to_string(),
        "--root".to_string(),
        root.display().to_string(),
        "--workspace".to_string(),
        root.join("workspace").display().to_string(),
        "--script-a".to_string(),
        script_a.display().to_string(),
        "--report".to_string(),
        report_path(root).display().to_string(),
    ];
    if let Some(script_b) = script_b {
        args.push("--script-b".to_string());
        args.push(script_b.display().to_string());
    }
    args
}

/// Runs the external client and returns its report **and** its output.
///
/// `None` means the precondition was missing. The caller states what it expects of the exit
/// status: the acceptance run must succeed, the negative control must not.
fn run_external(
    root: &Path,
    script_a: &Path,
    script_b: Option<&Path>,
    extra: &[&str],
) -> Option<(Value, std::process::Output)> {
    let sdk = external_precondition()?;
    let mut args = external_args(root, script_a, script_b);
    args.extend(extra.iter().map(|value| value.to_string()));
    let output = Command::new("node")
        .arg(client_path())
        .args(&args)
        .env("NODE_PATH", &sdk)
        .output()
        .expect("node runs");
    let report = std::fs::read_to_string(report_path(root)).unwrap_or_else(|error| {
        panic!(
            "the external client wrote no report at {}: {error}\n--- stdout ---\n{}\n\
                 --- stderr ---\n{}",
            report_path(root).display(),
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        )
    });
    Some((
        serde_json::from_str(&report).expect("the report is JSON"),
        output,
    ))
}

/// Runs the external client for the acceptance conversation, and fails the test when the
/// client's own verdict is "a frame was not accepted".
fn run_external_client(root: &Path, script_a: &Path, script_b: &Path) -> Option<Value> {
    let (report, output) = run_external(root, script_a, Some(script_b), &[])?;
    assert_success(&output, "the external client");
    Some(report)
}

fn assert_success(output: &std::process::Output, what: &str) {
    assert!(
        output.status.success(),
        "{what} failed ({}):\n--- stdout ---\n{}\n--- stderr ---\n{}",
        output.status,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}

/// Every observation of one kind, from the external client's normalized log.
fn events_of<'a>(report: &'a Value, kind: &str) -> Vec<&'a Value> {
    report["events"]
        .as_array()
        .expect("events")
        .iter()
        .filter(|event| event["kind"] == json!(kind))
        .collect()
}

fn external_updates<'a>(report: &'a Value, kind: &str) -> Vec<&'a Value> {
    events_of(report, "update")
        .into_iter()
        .map(|event| &event["update"])
        .filter(|update| update["sessionUpdate"] == json!(kind))
        .collect()
}

/// The counts are the client's own account of what it received, so a test can state a number
/// instead of counting `events` a second time and calling the agreement of two computations
/// a fact.
fn counts(report: &Value) -> &Value {
    &report["counts"]
}

fn count(report: &Value, key: &str) -> u64 {
    counts(report)[key]
        .as_u64()
        .unwrap_or_else(|| panic!("the report states `{key}`: {report}"))
}

/// Nothing the gateway sent was outside the published schema or this harness's own rules.
///
/// This is the gate's own verdict: `rejected` is the list of frames the client refused, and
/// the exit status above already said the run failed for any of them that came from the
/// gateway. Asserted here as well so the report — not only the exit code — carries the fact.
fn assert_no_frame_rejected(report: &Value) {
    assert_eq!(
        count(report, "rejectedFromGateway"),
        0,
        "the strict layer refused frames the gateway sent: {:?}",
        report["rejected"]
    );
    assert_eq!(
        report["rejected"].as_array().expect("rejected").len(),
        0,
        "{:?}",
        report["rejected"]
    );
}

/// Every content chunk names the message it belongs to.
///
/// ACP makes `messageId` optional, which is why this is asserted here and not left to the
/// schema: a gateway that never sent one would pass every schema check ever written. Both
/// halves are asserted — the raw line the gateway sent, and the update the reference client
/// parsed out of it, because a field the SDK's zod schema stripped would look the same as a
/// field that never arrived.
fn assert_every_chunk_names_its_message(report: &Value) {
    for (kind, key) in [
        ("user_message_chunk", "userMessageChunks"),
        ("agent_message_chunk", "agentMessageChunks"),
        ("agent_thought_chunk", "agentThoughtChunks"),
    ] {
        let total = count(report, key);
        let named = count(report, &format!("{key}WithMessageId"));
        assert_eq!(
            named, total,
            "{total} `{kind}` frame(s) arrived and {named} carried a `messageId`: {:?}",
            report["messageIds"]
        );
    }
    assert_eq!(
        count(report, "parsedChunksWithoutMessageId"),
        0,
        "the SDK's own parsed updates lost the `messageId` on some chunk"
    );
    assert!(
        count(report, "agentMessageChunks") >= 1,
        "no answer chunk at all, so the assertion above would pass vacuously: {:?}",
        counts(report)
    );
    // ACP: "All chunks belonging to the same message share the same `messageId`. A change in
    // `messageId` indicates a new message has started." The model's reasoning is not its
    // answer, so the two never share one — a client that keyed on the id would otherwise
    // merge a thought into the reply it precedes.
    let thoughts: Vec<&str> = report["messageIds"]["thought"]
        .as_array()
        .expect("thought ids")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let answers: Vec<&str> = report["messageIds"]["agent"]
        .as_array()
        .expect("agent ids")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    if !thoughts.is_empty() {
        assert!(
            thoughts.iter().all(|id| !answers.contains(id)),
            "a thought and an answer share a `messageId` ({thoughts:?} vs {answers:?}), so a \
             client keyed on it would merge them into one message"
        );
    }
}

fn external_prompt<'a>(report: &'a Value, submission: &str) -> &'a Value {
    events_of(report, "prompt")
        .into_iter()
        .find(|event| event["submissionId"] == json!(submission))
        .unwrap_or_else(|| panic!("no prompt reply for {submission}: {:?}", report["events"]))
}

fn external_error<'a>(report: &'a Value, method: &str) -> &'a Value {
    events_of(report, "rpc-error")
        .into_iter()
        .find(|event| event["method"] == json!(method))
        .unwrap_or_else(|| {
            panic!(
                "{method} was not refused; the client saw {:?}",
                report["events"]
            )
        })
}

// ---------------------------------------------------------------- leg A: the test

/// The whole chain, through the protocol's own client implementation.
///
/// This is the test ledger G3 asked for: an external client, one session, one process, from
/// `initialize` to a replayed history after a restart.
#[test]
fn the_published_acp_client_drives_a_complete_chain() {
    let root = temp_dir("external");
    let workspace = root.join("workspace");
    let written = workspace.join("written.txt");
    let refused = workspace.join("cancelled.txt");
    let script_a = write_script(
        &root,
        "script-a.json",
        vec![
            {
                let mut turn = write_call(&written, "written by the external client\n");
                turn.reasoning = "I should write the file first.".into();
                turn
            },
            ScriptedTurn::text("wrote it"),
            {
                let mut slow = ScriptedTurn::text("slow answer");
                slow.reasoning = "thinking before the slow answer".into();
                slow.chunk_delay_ms = Some(5_000);
                slow
            },
            ScriptedTurn::text("survived the cancel"),
            ScriptedTurn::text("the next answer"),
            write_call(&refused, "must not be written\n"),
            ScriptedTurn::text("after the pending-approval cancel"),
            ScriptedTurn::text("unused-8"),
        ],
    );
    let script_b = write_script(
        &root,
        "script-b.json",
        vec![
            ScriptedTurn::text("after the reload"),
            ScriptedTurn::text("unused-b"),
        ],
    );

    let Some(report) = run_external_client(&root, &script_a, &script_b) else {
        eprintln!("the external leg did not run; the in-repo legs below still cover the surface");
        let _ = std::fs::remove_dir_all(root);
        return;
    };
    eprintln!(
        "external client: {} {}",
        report["sdk"], report["sdkVersion"]
    );

    // -- what the client negotiated -------------------------------------------
    let init = events_of(&report, "initialize")
        .into_iter()
        .next()
        .expect("the client initialized");
    assert_eq!(
        init["result"]["protocolVersion"],
        json!(1),
        "one stated version: {init}"
    );
    assert_eq!(
        init["result"]["agentCapabilities"]["loadSession"],
        json!(true)
    );
    let session = report["steps"]["sessionId"]
        .as_str()
        .expect("a session id")
        .to_string();
    assert_eq!(
        report["sdk"],
        json!("@agentclientprotocol/sdk"),
        "the gate must run the 2.x package: 0.4.5's schema has neither `compaction_update` nor \
         `ContentChunk.messageId`, so it could not check the frames this asks about: {report}"
    );
    assert!(
        report["schemaPath"]
            .as_str()
            .unwrap_or_default()
            .replace('\\', "/")
            .contains("schema/v1/schema.json"),
        "the frames are checked against the schema the SDK ships: {}",
        report["schemaPath"]
    );
    assert_eq!(
        report["capabilities"]["compaction"],
        json!(true),
        "this run declared ACP's `session.compaction`: {report}"
    );
    // -- the wire itself -----------------------------------------------------
    // Every frame that arrived passed the published schema *and* this harness's own two
    // rules (a named message on every chunk, and no compaction frame to a client that did
    // not ask for one). Nothing was stripped: a key the schema does not declare is a
    // rejection, not a silence.
    assert_no_frame_rejected(&report);
    assert_every_chunk_names_its_message(&report);

    // Replies are gated, not recorded. Every reply this run received was judged against the
    // `$defs` entry the protocol declares for it, and a key that entry does not name fails the
    // run (the client exits 3, which the assertion above already made the test's own verdict).
    // The `session/load` reply used to carry a top-level `sessionId` that `LoadSessionResponse`
    // does not declare; that is exactly the fact this gate now refuses.
    let responses = report["responses"].as_array().expect("responses");
    assert!(
        responses.len() >= 2,
        "every reply this run received got a verdict: {responses:?}"
    );
    for response in responses {
        assert!(
            response["ok"].is_boolean() && response["definition"].is_string(),
            "each verdict names the `$defs` entry it was judged against: {response}"
        );
        assert_eq!(
            response["gated"],
            json!(true),
            "a verdict that does not count toward the exit status is a note, not a gate: \
             {response}"
        );
        assert_eq!(
            response["ok"],
            json!(true),
            "the {} reply is not strictly clean, so it declares keys `{}` does not: {response}",
            response["method"],
            response["definition"]
        );
    }
    assert!(
        responses
            .iter()
            .any(|response| response["method"] == json!("session/load")),
        "the load reply was judged too: {responses:?}"
    );

    // -- the tool call has a life --------------------------------------------
    let begins = external_updates(&report, "tool_call");
    assert_eq!(
        begins.len(),
        2,
        "two calls were asked for, so two begin frames: {:?}",
        report["events"]
    );
    let tool_call_id = begins[0]["toolCallId"].as_str().expect("a tool call id");
    let updates = external_updates(&report, "tool_call_update");
    let statuses: Vec<String> = updates
        .iter()
        .filter(|update| update["toolCallId"] == json!(tool_call_id))
        .map(|update| update["status"].as_str().unwrap_or_default().to_string())
        .collect();
    assert_eq!(
        statuses,
        vec!["in_progress", "completed"],
        "the approved call runs and then completes: {updates:?}"
    );
    assert_eq!(
        begins[0]["kind"],
        json!("edit"),
        "a write is ACP's `edit` kind: {begins:?}"
    );

    // -- the permission card -------------------------------------------------
    let cards = events_of(&report, "permission");
    assert_eq!(
        cards.len(),
        2,
        "one card per tool call that asks: {cards:?}"
    );
    let card = cards[0];
    assert_eq!(
        card["toolCall"]["toolCallId"],
        json!(tool_call_id),
        "the card must name the same call the tool frames name, or a client cannot \
         attach the request to the row it is showing: {card}"
    );
    let options: Vec<String> = card["options"]
        .as_array()
        .expect("options")
        .iter()
        .map(|option| option["optionId"].as_str().unwrap_or_default().to_string())
        .collect();
    assert_eq!(options, vec!["allow", "reject"], "{card}");
    assert_eq!(
        begins[1]["toolCallId"], cards[1]["toolCall"]["toolCallId"],
        "the second card names the second call, as the first card names the first"
    );
    for option in card["options"].as_array().expect("options") {
        assert!(
            option["kind"]
                .as_str()
                .unwrap_or_default()
                .starts_with("allow")
                || option["kind"]
                    .as_str()
                    .unwrap_or_default()
                    .starts_with("reject"),
            "ACP's option kind vocabulary: {option}"
        );
    }
    let meta = &card["toolCall"]["_meta"];
    for dimension in IDENTITY_FIVE {
        assert!(
            meta["identity"][dimension].is_string(),
            "the card carries the identity dimension {dimension}: {card}"
        );
    }
    assert_eq!(
        meta["identity"]["sessionId"],
        json!(session),
        "and the identity is this session's: {card}"
    );
    for field in [
        "requestId",
        "operationId",
        "approvalRevision",
        "notificationId",
        "expiresAt",
        "targetDigest",
        "normalizedTarget",
    ] {
        assert!(
            !meta[field].is_null(),
            "the card carries {field}, so an answer names exactly one approval: {card}"
        );
    }

    // -- the turn finished and the file is there ------------------------------
    assert_eq!(
        external_prompt(&report, "ext-1")["stopReason"],
        json!("end_turn")
    );
    assert_eq!(
        std::fs::read_to_string(&written).expect("the approved write happened"),
        "written by the external client\n"
    );
    let message = external_updates(&report, "agent_message_chunk")
        .into_iter()
        .filter_map(|update| update["content"]["text"].as_str())
        .collect::<String>();
    assert!(
        message.contains("wrote it"),
        "the model's words travel as chunks: {message:?}"
    );

    // -- reasoning arrives as reasoning, diagnostics do not ------------------
    let thoughts = external_updates(&report, "agent_thought_chunk");
    let thought_text = thoughts
        .iter()
        .filter_map(|update| update["content"]["text"].as_str())
        .collect::<String>();
    assert!(
        thought_text.contains("I should write the file first."),
        "the model's own reasoning reaches the client as `agent_thought_chunk`: {thoughts:?}"
    );
    assert!(
        !thought_text.contains("progress:") && !thought_text.contains("warning:"),
        "a harness diagnostic is not the model's thinking and must not be dressed as it: \
         {thoughts:?}"
    );
    let cancelled_meta = &external_prompt(&report, "ext-2")["meta"];
    assert!(
        !cancelled_meta["diagnostics"]
            .as_array()
            .expect("a diagnostics array, even when empty")
            .is_empty(),
        "and what the harness noticed is stated on the reply instead of being dropped: \
         {cancelled_meta}"
    );

    // -- a cancel stops one turn, not the session ----------------------------
    assert_eq!(
        external_prompt(&report, "ext-2")["stopReason"],
        json!("cancelled"),
        "the cancelled turn says so"
    );
    assert_eq!(
        external_prompt(&report, "ext-3")["stopReason"],
        json!("end_turn"),
        "the next turn on the same session must run: {:?}",
        external_prompt(&report, "ext-3")
    );
    assert_eq!(
        external_prompt(&report, "ext-3")["meta"]["modelCalls"],
        json!(1),
        "and it makes exactly one model call: {:?}",
        external_prompt(&report, "ext-3")
    );
    let texts = external_updates(&report, "agent_message_chunk")
        .into_iter()
        .filter_map(|update| update["content"]["text"].as_str())
        .collect::<String>();
    assert!(
        texts.contains("survived the cancel"),
        "the post-cancel turn is the next scripted turn, so nothing extra was spent: {texts:?}"
    );
    assert!(
        !texts.contains("unused-8"),
        "and the sentinel turn was never reached: {texts:?}"
    );

    // -- one turn at a time per session --------------------------------------
    assert!(
        events_of(&report, "declare")
            .iter()
            .all(|event| event["method"] != json!("prompt.concurrent")),
        "a second prompt while one is in flight must be refused, not interleaved"
    );
    let concurrent = external_error(&report, "prompt.concurrent");
    assert_eq!(concurrent["code"], json!(-32600), "{concurrent}");
    assert_eq!(concurrent["data"]["busy"], json!(true), "{concurrent}");
    // The probe is sent while ext-1 still holds its permission card, so the refusal has to
    // name ext-1's turn — not whichever turn the session ran next.
    let in_flight = &external_prompt(&report, "ext-1")["meta"];
    assert_eq!(
        concurrent["data"]["turnId"], in_flight["turnId"],
        "the refusal names the turn that is actually in flight: {concurrent}"
    );
    assert_ne!(
        concurrent["data"]["turnId"], cancelled_meta["turnId"],
        "and not a later turn of the same session: {concurrent}"
    );
    assert_eq!(cancelled_meta["modelCalls"], json!(1), "{cancelled_meta}");
    assert!(
        concurrent["message"].as_str().unwrap_or_default().len() > 10,
        "the refusal says why: {concurrent}"
    );

    // -- a pending card closed by a cancel -----------------------------------
    assert_eq!(
        events_of(&report, "permission-answered")[1]["optionId"],
        Value::Null,
        "the second card was answered with ACP's `cancelled` outcome, not with an option"
    );
    assert_eq!(
        external_prompt(&report, "ext-6")["stopReason"],
        json!("cancelled"),
        "a cancel while a card is pending closes the turn: {:?}",
        external_prompt(&report, "ext-6")
    );
    assert!(
        !refused.exists(),
        "and nothing the card was asking about may have run"
    );

    // -- unsupported is said out loud ----------------------------------------
    for method in [
        "session/set_mode",
        "session/set_model",
        "authenticate",
        "ext/unknown",
        "prompt.image",
        "prompt.unknown-session",
    ] {
        let error = external_error(&report, method);
        assert!(
            error["code"].as_i64().is_some(),
            "{method} must come back as a JSON-RPC error, not a simulated success: {error}"
        );
    }

    // -- history is replayed after a restart, and no model call is spent ------
    let loaded = events_of(&report, "loaded")
        .into_iter()
        .next()
        .unwrap_or_else(|| {
            panic!(
                "the client could not load the session: {:?}",
                report["events"]
            )
        });
    assert_eq!(loaded["result"]["_meta"]["replayed"], json!(true));
    assert_eq!(
        loaded["result"]["_meta"]["userMessages"],
        json!(5),
        "five prompts were recorded (the refused one was not): {loaded}"
    );
    assert_eq!(
        loaded["result"]["_meta"]["agentMessages"],
        json!(3),
        "three turns answered with a body (the cancelled ones have none to replay): {loaded}"
    );
    // The protocol's own client cannot see `_meta` on a content chunk (the reference zod
    // schemas declare no `_meta` there and strip it), so the signal a real client has is
    // ACP's own: everything between `initialize` and the load's reply is the history. The
    // count below is therefore read off what arrived in that window, and compared with the
    // count the reply states.
    let all = report["events"].as_array().expect("events");
    let restart = all
        .iter()
        .position(|event| event["kind"] == json!("initialize-after-restart"))
        .expect("the second process initialized");
    let answered = all
        .iter()
        .position(|event| event["kind"] == json!("loaded"))
        .expect("the load was answered");
    let replayed: Vec<&Value> = all[restart..answered]
        .iter()
        .filter(|event| event["kind"] == json!("update"))
        .map(|event| &event["update"])
        .filter(|update| {
            matches!(
                update["sessionUpdate"].as_str(),
                Some("user_message_chunk") | Some("agent_message_chunk")
            )
        })
        .collect();
    assert_eq!(
        replayed.len(),
        loaded["result"]["_meta"]["messages"].as_u64().unwrap() as usize,
        "the reply's count is the count that was actually sent: {replayed:?}"
    );
    assert_eq!(
        replayed
            .iter()
            .filter(|update| update["sessionUpdate"] == json!("user_message_chunk"))
            .count(),
        5,
        "every recorded prompt comes back exactly once"
    );
    let after = external_prompt(&report, "ext-load-1");
    assert_eq!(
        after["stopReason"],
        json!("end_turn"),
        "the loaded session accepts a new turn: {after:?}"
    );
    assert_eq!(after["meta"]["modelCalls"], json!(1));

    // -- the gateway exits when its client goes away -------------------------
    let closed = &report["steps"]["exitOnEof"];
    assert_eq!(
        closed["exited"],
        json!(true),
        "a gateway whose client closed stdin must exit; it stayed alive and kept the \
         store lease: {closed}"
    );
    assert!(
        closed["ms"].as_u64().unwrap_or(u64::MAX) < 5_000,
        "and it exits promptly: {closed}"
    );

    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------- leg A: the new frames

/// The window the compaction scenario declares, and why it is this number.
///
/// Six prompts of ~1 800 tokens each against a 9 000-token window: by the third or fourth the
/// estimate no longer fits and the loop folds the history it wrote. No smaller, because a
/// window under the tool set's own cost cannot hold a conversation at all and the run would
/// test the refusal instead of a cut (`acp_compaction_roundtrip.rs` states the same numbers
/// for the same reason, from a client written here).
const COMPACTION_WINDOW: &str = "9000";
const COMPACTION_OUTPUT: &str = "400";

/// A run of the external client that folds its history, and what it saw.
///
/// The same conversation runs twice below — once by a client that declared
/// `clientCapabilities.session.compaction` and once by one that did not — because the
/// capability is the only difference. A frame on the silent side would be a frame ACP forbids.
fn external_compaction_run(label: &str, declared: bool) -> Option<Value> {
    let root = temp_dir(label);
    let script = write_script(
        &root,
        "script.json",
        vec![ScriptedTurn::text("the answer to that"); 24],
    );
    let mut extra = vec![
        "--scenario",
        "compaction",
        "--context-window",
        COMPACTION_WINDOW,
        "--max-output-tokens",
        COMPACTION_OUTPUT,
    ];
    if !declared {
        extra.push("--no-compaction");
    }
    let (report, output) = run_external(&root, &script, None, &extra)?;
    assert_success(&output, "the external client");
    let _ = std::fs::remove_dir_all(&root);
    Some(report)
}

/// The `compactionId`s announced in one slice of the event log, in arrival order.
fn compaction_ids(events: &[&Value]) -> Vec<String> {
    events
        .iter()
        .filter(|event| event["kind"] == json!("update"))
        .filter(|event| event["update"]["sessionUpdate"] == json!("compaction_update"))
        .filter_map(|event| event["update"]["compactionId"].as_str())
        .map(str::to_string)
        .collect()
}

/// A client that asked for compaction updates is told about every cut, on both of ACP's
/// channels, under one id — and its own chunks stay named.
#[test]
fn a_compacting_conversation_reaches_the_external_client_as_acp_frames() {
    let Some(report) = external_compaction_run("ext-compaction", true) else {
        eprintln!("the external leg did not run");
        return;
    };
    assert_eq!(
        report["capabilities"]["compaction"],
        json!(true),
        "this run declared the capability"
    );
    assert_no_frame_rejected(&report);
    assert_every_chunk_names_its_message(&report);

    let updates = count(&report, "compactionUpdates");
    let summaries = count(&report, "compactionSummaryChunks");
    assert!(
        updates >= 1,
        "six prompts of ~1800 tokens against a {} token window produced no \
         `compaction_update` at all, so every assertion about a cut would pass vacuously: {:?}",
        COMPACTION_WINDOW,
        counts(&report)
    );
    assert!(
        summaries >= 1,
        "ACP has a second channel for a cut's summary and this gateway says it uses it: {:?}",
        counts(&report)
    );

    // One cut is one entity: the update states it, the chunk appends to it. The ids must
    // therefore name the same entities — a summary chunk under an id of its own would file
    // one cut's text under two things.
    let ids: Vec<String> = report["compaction"]["ids"]
        .as_array()
        .expect("ids")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    let chunk_ids: Vec<String> = report["compaction"]["summaryChunkIds"]
        .as_array()
        .expect("summary chunk ids")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    assert!(!ids.is_empty(), "{report}");
    for id in &chunk_ids {
        assert!(
            ids.contains(id),
            "a `compaction_summary_chunk` names `{id}`, which no `compaction_update` in this \
             run named: {ids:?}"
        );
    }
    // Every cut ACP names here is a finished one: a cut this harness starts and never
    // finishes leaves no record, so `in_progress` would be a status nothing ever left.
    for status in report["compaction"]["statuses"]
        .as_array()
        .expect("statuses")
    {
        assert_eq!(
            status,
            &json!("completed"),
            "the record is the cut being finished: {report}"
        );
    }

    // The same cuts, again, on a reconnect: the id is the record's own, so a client that
    // reads the cut twice patches one entity instead of creating a second.
    let events = report["events"].as_array().expect("events");
    let restart = events
        .iter()
        .position(|event| event["kind"] == json!("initialize-after-restart"))
        .expect("the second process initialized");
    let loaded = events
        .iter()
        .position(|event| event["kind"] == json!("loaded"))
        .expect("the load was answered");
    let refs: Vec<&Value> = events.iter().collect();
    let live = compaction_ids(&refs[..restart]);
    let replayed = compaction_ids(&refs[restart..loaded]);
    assert!(
        !live.is_empty() && !replayed.is_empty(),
        "one side of the restart announced no cut (live {live:?}, replayed {replayed:?})"
    );
    assert_eq!(
        live, replayed,
        "the replay must announce the same cuts, in log order, under the same ids"
    );
    // The ids are entities, not frames: one cut announced live and again on the reconnect is
    // one id and two frames. So the id set is the live set, and the frame count is the two
    // sides added together — the difference is the replay, not a second entity.
    assert_eq!(
        ids.len(),
        live.len(),
        "the id set this run collected is the cuts it saw live, with nothing invented by the \
         replay: ids {ids:?}, live {live:?}"
    );
    assert_eq!(
        updates as usize,
        live.len() + replayed.len(),
        "one `compaction_update` per cut per side of the restart: {report}"
    );

    // The reply's own count is the count that was sent, and it is the log's, not the
    // client's: a client that saw frames for four cuts was sent four.
    let meta = &events[loaded]["result"]["_meta"];
    assert_eq!(
        meta["compactions"].as_u64().unwrap_or(0),
        live.len() as u64,
        "the load reply counts the cuts it replayed: {meta}"
    );
    assert!(
        meta["cuts"].as_u64().unwrap_or(0) >= live.len() as u64,
        "and the log holds at least the cuts it sent: {meta}"
    );
}

/// The counter-example: the same conversation, the same window, the same cuts — by a client
/// that declared no `session.compaction`. It must be sent none, and the log must still hold
/// them, or the silence would prove nothing.
#[test]
fn a_client_that_declared_no_compaction_is_sent_no_compaction_frame() {
    let Some(report) = external_compaction_run("ext-compaction-silent", false) else {
        eprintln!("the external leg did not run");
        return;
    };
    assert_eq!(report["capabilities"]["compaction"], json!(false));
    assert_eq!(
        count(&report, "compactionUpdates"),
        0,
        "ACP says these frames may only go to a client that advertised the capability: {:?}",
        report["compaction"]
    );
    assert_eq!(count(&report, "compactionSummaryChunks"), 0);
    assert_eq!(
        report["steps"]["replay"]["compactionUpdates"],
        json!(0),
        "not on the replay path either: {:?}",
        report["steps"]["replay"]
    );

    let loaded = events_of(&report, "loaded")
        .into_iter()
        .next()
        .expect("the replay happened");
    let meta = &loaded["result"]["_meta"];
    assert!(
        meta["cuts"].as_u64().unwrap_or(0) >= 1,
        "the same prompts compacted for the client that asked, so this log must hold a cut \
         too; without one the silence asserted above proves nothing: {loaded}"
    );
    assert_eq!(
        meta["compactions"],
        json!(0),
        "and nothing was sent to a client that did not advertise: {loaded}"
    );
    // The conversation still replays: silence about a cut is not an empty history.
    assert!(
        count(&report, "userMessageChunks") >= 1,
        "the person's own words still come back: {:?}",
        counts(&report)
    );
    // Silence was a choice, not an unvalidated pass: the client would have refused such a
    // frame, which is what the negative control below shows it doing.
    assert_no_frame_rejected(&report);
    assert_every_chunk_names_its_message(&report);
}

/// The red case this gate exists for: a frame that is wrong must be **refused**, and the
/// refusal must fail the run.
///
/// A gate that accepted a chunk with no `messageId` would have passed the whole night the
/// field was added, so this runs the client once with one real chunk's `messageId` deleted and
/// fed back through the same validation — counted as a frame the gateway sent, which is where
/// a real one lands. The client must exit non-zero and say what was wrong with it.
#[test]
fn the_external_client_refuses_a_chunk_that_does_not_name_its_message() {
    let root = temp_dir("ext-poison-messageid");
    // The compaction scenario is the cheapest run that streams answers: six prompts, and the
    // broken frame is the first `agent_message_chunk` of the first of them.
    let script = write_script(
        &root,
        "script.json",
        vec![ScriptedTurn::text("the answer to that"); 24],
    );
    let Some((report, output)) = run_external(
        &root,
        &script,
        None,
        &[
            "--scenario",
            "compaction",
            "--context-window",
            COMPACTION_WINDOW,
            "--max-output-tokens",
            COMPACTION_OUTPUT,
            "--poison",
            "missing-messageid",
            "--poison-origin",
            "gateway",
        ],
    ) else {
        eprintln!("the external leg did not run");
        return;
    };
    assert!(
        !output.status.success(),
        "the client must fail the run when a frame it received is not compliant, and it \
         succeeded instead:\n--- stderr ---\n{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        output.status.code(),
        Some(3),
        "the gate's own exit code for `a frame was rejected`:\n--- stderr ---\n{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("REJECTED (requirement/chunk.messageId)"),
        "the client states what it refused, on stderr: {stderr}"
    );

    let poison = &report["poison"];
    assert_eq!(poison["rejected"], json!(true), "{poison}");
    assert_eq!(poison["rule"], json!("chunk.messageId"), "{poison}");
    let message = poison["errors"][0]["message"]
        .as_str()
        .unwrap_or_default()
        .to_string();
    assert!(
        message.contains("messageId"),
        "the refusal names the field: {message}"
    );
    assert!(
        message.contains("agent_message_chunk"),
        "and the frame it was about: {message}"
    );
    assert_eq!(
        count(&report, "rejectedFromGateway"),
        1,
        "the broken frame was counted where a real one would be: {:?}",
        report["rejected"]
    );
    let _ = std::fs::remove_dir_all(root);
}

/// The other half of the same control: a `compaction_update` sent to a client that did not
/// declare the capability is a frame ACP forbids, and this client refuses it.
#[test]
fn the_external_client_refuses_compaction_it_did_not_ask_for() {
    let root = temp_dir("ext-poison-compaction");
    let script = write_script(
        &root,
        "script.json",
        vec![ScriptedTurn::text("the answer to that"); 24],
    );
    let Some((report, output)) = run_external(
        &root,
        &script,
        None,
        &[
            "--scenario",
            "compaction",
            "--context-window",
            COMPACTION_WINDOW,
            "--max-output-tokens",
            COMPACTION_OUTPUT,
            "--poison",
            "undeclared-compaction",
        ],
    ) else {
        eprintln!("the external leg did not run");
        return;
    };
    assert_success(
        &output,
        "the external client (control counted as the control)",
    );
    let poison = &report["poison"];
    assert_eq!(
        poison["rejected"],
        json!(true),
        "a cut reported to a client that never declared `session.compaction` must be refused: \
         {poison}"
    );
    assert_eq!(poison["rule"], json!("compaction.capability"), "{poison}");
    let message = poison["errors"][0]["message"]
        .as_str()
        .unwrap_or_default()
        .to_string();
    assert!(
        message.contains("session.compaction"),
        "the refusal names the capability that was not declared: {message}"
    );
    // The run really did have a cut to break — otherwise the control would have been about
    // nothing.
    assert!(
        count(&report, "compactionUpdates") >= 1,
        "{:?}",
        counts(&report)
    );
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------- leg B: the tests

/// The red case ledger G3 names: after one `session/cancel`, the session was dead — every
/// later prompt came back `cancelled` with `modelCalls: 0` and no text, because the gateway
/// kept one cancel token per session and cancelled it for good.
#[test]
fn a_cancelled_turn_does_not_kill_the_session() {
    let root = temp_dir("cancel-once");
    let target = root.join("workspace").join("approved.txt");
    let script = write_script(
        &root,
        "script.json",
        vec![
            write_call(&target, "approved by the client\n"),
            ScriptedTurn::text("wrote it"),
            {
                let mut slow = ScriptedTurn::text("slow answer");
                slow.reasoning = "thinking before the slow answer".into();
                slow.chunk_delay_ms = Some(5_000);
                slow
            },
            ScriptedTurn::text("survived the cancel"),
            ScriptedTurn::text("unused-5"),
        ],
    );
    let mut wire = Wire::spawn(&root, &script);
    let session = wire.handshake();

    // A tool call the client approves: the chain's first half, over the wire.
    let approved = wire.start(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "write it"}],
               "_meta": {"submissionId": "cancel-0"}}),
    );
    let card = wire.await_request("session/request_permission");
    wire.answer(&card, "allow");
    let done = wire.await_response(approved);
    assert_eq!(done["result"]["stopReason"], json!("end_turn"), "{done}");
    assert_eq!(
        std::fs::read_to_string(&target).expect("the approved write happened"),
        "approved by the client\n"
    );

    let slow = wire.start(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "take your time"}],
               "_meta": {"submissionId": "cancel-1"}}),
    );
    loop {
        let frame = wire.recv(60);
        assert_ne!(
            frame["id"],
            json!(slow),
            "turn settled before dispatch: {frame}"
        );
        if frame["params"]["update"]["sessionUpdate"] == json!("agent_thought_chunk") {
            break;
        }
    }
    wire.notify("session/cancel", json!({"sessionId": session}));
    let cancelled = wire.await_response(slow);
    assert_eq!(
        cancelled["result"]["stopReason"],
        json!("cancelled"),
        "the cancelled turn says so: {cancelled}"
    );
    assert_eq!(
        cancelled["result"]["_meta"]["modelCalls"],
        json!(1),
        "exactly the one model call that was in flight: {cancelled}"
    );

    let next = wire.prompt(&session, "cancel-2", "are you still there?");
    assert_eq!(
        next["result"]["stopReason"],
        json!("end_turn"),
        "a cancel is a statement about one turn, not about the session: {next}"
    );
    assert_eq!(
        next["result"]["_meta"]["modelCalls"],
        json!(1),
        "and the cancelled turn spent nothing extra: {next}"
    );
    let text = Wire::text_of(&Wire::of_kind(
        &wire.updates(&session),
        "agent_message_chunk",
    ));
    assert!(
        text.contains("survived the cancel"),
        "the next scripted turn is the one that ran: {text:?}"
    );
    assert!(
        !text.contains("unused-5"),
        "no extra model call was spent on the cancel: {text:?}"
    );

    // And the session keeps working: a cancel must not be a one-way door either way.
    let third = wire.prompt(&session, "cancel-3", "and again?");
    assert_eq!(third["result"]["stopReason"], json!("end_turn"), "{third}");
    let _ = std::fs::remove_dir_all(root);
}

/// A cancel that arrives while a permission card is pending: the turn closes at once, the
/// answer is ACP's `cancelled` outcome, and the tool never runs.
#[test]
fn a_cancel_closes_a_pending_permission_card() {
    let root = temp_dir("pending");
    let target = root.join("workspace").join("never.txt");
    let script = write_script(
        &root,
        "script.json",
        vec![
            write_call(&target, "must not be written\n"),
            ScriptedTurn::text("after the cancel"),
        ],
    );
    let mut wire = Wire::spawn(&root, &script);
    let session = wire.handshake();

    let id = wire.start(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "write it"}],
               "_meta": {"submissionId": "pending-1"}}),
    );
    let card = wire.await_request("session/request_permission");
    assert_eq!(card["params"]["sessionId"], json!(session));

    let started = Instant::now();
    wire.notify("session/cancel", json!({"sessionId": session}));
    wire.answer_cancelled(&card);
    let closed = wire.await_response(id);
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "a cancelled turn must close at once, took {:?}",
        started.elapsed()
    );
    assert_eq!(
        closed["result"]["stopReason"],
        json!("cancelled"),
        "{closed}"
    );
    assert_eq!(
        closed["result"]["_meta"]["toolExecutions"],
        json!(0),
        "nothing ran: {closed}"
    );
    assert!(
        !target.exists(),
        "a card answered `cancelled` must leave no side effect"
    );

    // The card named a real operation: the durable record of that call exists and the card
    // is about the same call the tool frames describe.
    let exported = pet_store::export_read_only(&root, 500).expect("read-only export");
    let call = exported
        .records
        .iter()
        .find(|event| event.category == Category::ToolCall)
        .expect("the call was recorded before the approval was asked");
    let operation_id = call.payload["operationId"]
        .as_str()
        .expect("an operation id");
    assert_eq!(
        card["params"]["toolCall"]["toolCallId"],
        json!(operation_id),
        "the card must name the operation the log names, so an answer is attributable"
    );
    // The five identity dimensions on the card are the recorded ones, not invented ones.
    let identity = &card["params"]["toolCall"]["_meta"]["identity"];
    for dimension in IDENTITY_FIVE {
        assert_eq!(
            identity[dimension],
            call.identity.to_value()[dimension],
            "the card's {dimension} must be the record's {dimension}"
        );
    }
    assert_eq!(
        call.identity.to_value()["turnId"],
        card["params"]["toolCall"]["_meta"]["identity"]["turnId"],
        "and the card names the turn it belongs to"
    );

    let _ = std::fs::remove_dir_all(root);
}

/// One turn at a time, and a refusal that costs nothing.
#[test]
fn a_second_prompt_on_a_busy_session_is_refused() {
    let root = temp_dir("busy");
    let script = write_script(
        &root,
        "script.json",
        vec![
            {
                let mut slow = ScriptedTurn::text("in flight");
                slow.delay_ms = Some(900);
                slow
            },
            ScriptedTurn::text("the next scripted turn"),
            ScriptedTurn::text("unused-3"),
        ],
    );
    let mut wire = Wire::spawn(&root, &script);
    let session = wire.handshake();

    let first = wire.start(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "a slow one"}],
               "_meta": {"submissionId": "busy-1"}}),
    );
    std::thread::sleep(Duration::from_millis(250));
    let second = wire.request(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "meanwhile"}],
               "_meta": {"submissionId": "busy-2"}}),
    );
    assert!(
        second.get("error").is_some(),
        "a second prompt while one is in flight must be refused: {second}"
    );
    assert!(
        second["error"]["message"]
            .as_str()
            .unwrap_or_default()
            .contains("in flight"),
        "and the refusal says what is happening: {second}"
    );
    let done = wire.await_response(first);
    assert_eq!(done["result"]["stopReason"], json!("end_turn"), "{done}");

    let nobody = wire.request("session/cancel", json!({"sessionId": "session:nope"}));
    assert_eq!(
        nobody["error"]["data"]["unsupported"],
        json!("session.cancel"),
        "a cancel for a session that does not exist cancelled nothing, and says so: {nobody}"
    );

    // The refusal consumed nothing: the next prompt still gets the next scripted turn.
    let third = wire.prompt(&session, "busy-3", "now?");
    assert_eq!(third["result"]["stopReason"], json!("end_turn"), "{third}");
    let text = Wire::text_of(&Wire::of_kind(
        &wire.updates(&session),
        "agent_message_chunk",
    ));
    assert!(
        text.contains("the next scripted turn") && !text.contains("unused-3"),
        "the refused prompt must not have taken a model call: {text:?}"
    );
    let _ = std::fs::remove_dir_all(root);
}

/// `session/load` after a restart: it replays, it does not re-run, and the loaded session
/// still works.
#[test]
fn a_load_replays_history_and_spends_no_model_call() {
    let root = temp_dir("load");
    let first_script = write_script(
        &root,
        "first.json",
        vec![ScriptedTurn::text("the first answer was this")],
    );
    let session = {
        let mut wire = Wire::spawn(&root, &first_script);
        let session = wire.handshake();
        let reply = wire.prompt(&session, "load-1", "what did I ask?");
        assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");
        session
    };

    // A second process, with its own script: if `session/load` spent a model call, the
    // prompt below would get that script's *second* turn.
    let second_script = write_script(
        &root,
        "second.json",
        vec![
            ScriptedTurn::text("after the reload"),
            ScriptedTurn::text("unused-b"),
        ],
    );
    let mut wire = Wire::spawn(&root, &second_script);
    let init = wire.request(
        "initialize",
        json!({"protocolVersion": 1, "clientCapabilities": {"terminal": false}}),
    );
    assert_eq!(
        init["result"]["agentCapabilities"]["loadSession"],
        json!(true)
    );
    let loaded = wire.request(
        "session/load",
        json!({"sessionId": session, "cwd": ".", "mcpServers": []}),
    );
    // The reply names no session of its own: ACP's `LoadSessionResponse` declares `modes`,
    // `configOptions` and `_meta`, and the client already said which session it meant. An
    // echoed id is a key the schema does not declare, which the external leg refuses outright,
    // so the reply is held to the declared keys here too.
    assert!(
        loaded.get("error").is_none(),
        "the load must be answered, not refused: {loaded}"
    );
    let result = loaded["result"]
        .as_object()
        .unwrap_or_else(|| panic!("the load was answered with a result: {loaded}"));
    for key in result.keys() {
        assert!(
            ["modes", "configOptions", "_meta"].contains(&key.as_str()),
            "`{key}` is not a key `LoadSessionResponse` declares: {loaded}"
        );
    }
    assert_eq!(loaded["result"]["_meta"]["replayed"], json!(true));
    assert_eq!(
        loaded["result"]["_meta"]["messages"],
        json!(2),
        "one user message and one answer: {loaded}"
    );
    let replayed = Wire::of_kind(&wire.updates(&session), "user_message_chunk");
    assert_eq!(
        replayed.len(),
        1,
        "the person's own words are replayed once: {replayed:?}"
    );
    // The replay is on the session the request named, and nothing this process was sent
    // belongs to another: the reply states no id, so the frames are what ties the load to it.
    let stray: Vec<&Value> = wire
        .seen
        .iter()
        .filter(|message| message["method"] == json!("session/update"))
        .filter(|message| message["params"]["sessionId"] != json!(session))
        .collect();
    assert!(
        stray.is_empty(),
        "every update the loaded gateway sent belongs to {session}: {stray:?}"
    );

    let reply = wire.prompt(&session, "load-2", "and now?");
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");
    assert_eq!(
        reply["result"]["_meta"]["modelCalls"],
        json!(1),
        "the load itself must not have spent a model call: {reply}"
    );
    let text = Wire::text_of(&Wire::of_kind(
        &wire.updates(&session),
        "agent_message_chunk",
    ));
    assert!(
        text.contains("after the reload"),
        "the prompt after a load gets the *first* scripted turn, so the load ran nothing: {text:?}"
    );
    assert!(!text.contains("unused-b"), "{text:?}");
    let _ = std::fs::remove_dir_all(root);
}

/// The gateway must not outlive its connection: a client that closes stdin is the normal
/// way a session ends, and a process that stays alive holds the store lease and refuses the
/// next gateway on the same root.
#[test]
fn the_gateway_exits_when_the_client_disconnects() {
    let root = temp_dir("exit");
    let script = write_script(&root, "script.json", vec![ScriptedTurn::text("unused")]);
    let mut wire = Wire::spawn(&root, &script);
    let _ = wire.handshake();
    wire.close_stdin();
    let code = wire.wait_for_exit(Duration::from_secs(10));
    assert_eq!(
        code,
        Some(0),
        "the gateway must exit once its client closes stdin (a process that stayed alive \
         holds the store lease; measured before the fix: still running after 30 s)"
    );
    let _ = std::fs::remove_dir_all(root);
}
