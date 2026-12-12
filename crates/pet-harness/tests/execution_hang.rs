//! The two defects the R2-Final report found in a real product turn, against the
//! real `pet-harness` process:
//!
//! 1. a scripted turn with **two tool calls** never terminated (45 s, no terminal);
//! 2. **`exec.run`** never even recorded its `tool_call`.
//!
//! Both were the same root cause: a `tool_call` whose target claimed
//! `versionState=present` without a sha256 `targetVersion` is rejected by the store,
//! so the tool never ran and the loop's error left the turn open. These tests drive
//! the real pipe, the real store and the real approval round trip, because the
//! failures only appeared when all of them were present.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-exec-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn profile_for(root: &Path) -> String {
    let name = root
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "default".to_string());
    format!("profile:{}", name.replace(['-', '.'], "_"))
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// A scripted turn as the file format the harness reads: `turns[].toolCalls`.
fn write_script(root: &Path, turns: Value) -> PathBuf {
    let path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        // The script states the model's window: a script file that declares
        // nothing is refused rather than run against a window nobody stated.
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": turns,
    });
    std::fs::write(
        &path,
        serde_json::to_string_pretty(&body).expect("script json"),
    )
    .expect("script file");
    path
}

fn spawn(root: &Path, script: &Path, approval: &str) -> (ServerProcess, Client) {
    let profile = profile_for(root);
    let mut child = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")))
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(script)
        .arg("--stdio")
        .arg("--approval")
        .arg(approval)
        // The scripts below cancel a turn that is held open by `test.sleep`, which the
        // production registry does not carry (H0-B14): the test surface is asked for
        // here, on the command line, and nowhere else.
        .arg("--test-tools")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness --stdio");
    let stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    (
        ServerProcess { child },
        Client {
            stdin,
            reader: BufReader::new(stdout),
            pending: None,
            next_id: 1,
            decision: "allow",
            answer_approvals: true,
            events: Vec::new(),
            approvals: Vec::new(),
            approval_responses: Vec::new(),
            profile,
        },
    )
}

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
}

/// A stdio client that keeps the durable frames it sees and answers approval
/// requests with one fixed decision, which is what a headless host does.
struct Client {
    stdin: ChildStdin,
    reader: BufReader<ChildStdout>,
    pending: Option<Value>,
    next_id: u64,
    decision: &'static str,
    /// When false the client keeps the request and never answers, which is how a turn
    /// that is cancelled *while waiting for approval* is reached.
    answer_approvals: bool,
    events: Vec<Value>,
    approvals: Vec<Value>,
    approval_responses: Vec<Value>,
    profile: String,
}

impl Client {
    fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stdin.write_all(&text).expect("write frame");
        self.stdin.flush().expect("flush");
    }

    fn read_frame(&mut self, timeout: Duration) -> Option<Value> {
        if let Some(frame) = self.pending.take() {
            return Some(frame);
        }
        let deadline = Instant::now() + timeout;
        loop {
            let mut line = String::new();
            if self.reader.read_line(&mut line).unwrap_or(0) == 0 {
                return None;
            }
            if Instant::now() > deadline {
                // Consumed bytes are data, not a timeout. A timeout only means
                // no frame arrived within this window; keep it for the next read.
                self.pending = serde_json::from_str(line.trim()).ok();
                return None;
            }
            let text = line.trim();
            if text.is_empty() {
                continue;
            }
            let Ok(value) = serde_json::from_str::<Value>(text) else {
                continue;
            };
            return Some(value);
        }
    }

    /// Reads until the response with `id` arrives, recording events and answering
    /// approval requests on the way.
    fn call(&mut self, id: u64, method: &str, params: Value, timeout: Duration) -> Value {
        self.send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }));
        let deadline = Instant::now() + timeout;
        loop {
            let frame = match self.read_frame(deadline.saturating_duration_since(Instant::now())) {
                Some(frame) => frame,
                None => panic!("no response to {method} within {timeout:?}"),
            };
            self.observe(&frame);
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
    }

    fn next_id(&mut self) -> u64 {
        self.next_id += 1;
        self.next_id
    }

    fn observe(&mut self, frame: &Value) {
        if frame.get("method").is_none() && frame.get("error").is_some() {
            self.approval_responses.push(frame.clone());
        }
        match frame["method"].as_str() {
            Some("event") => {
                if frame["params"]["class"] == "durable" {
                    self.events.push(frame["params"]["envelope"].clone());
                }
            }
            Some("approval.request") => {
                let request_id = frame["params"]["requestId"]
                    .as_str()
                    .expect("request id")
                    .to_string();
                let revision = frame["params"]["approvalRevision"].as_u64().unwrap_or(1);
                let target = frame["params"]["targetDigest"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string();
                self.approvals.push(frame["params"].clone());
                if !self.answer_approvals {
                    return;
                }
                let id = self.next_id();
                // Full scope: the server refuses an answer that omits any dimension.
                let mut identity = frame["params"]["identity"].clone();
                if let Some(map) = identity.as_object_mut() {
                    map.insert(
                        "operationId".to_string(),
                        frame["params"]["operationId"].clone(),
                    );
                    map.insert("requestId".to_string(), json!(request_id));
                }
                self.send(&json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "method": "approval.respond",
                    "params": {
                        "identity": identity,
                        "requestId": request_id,
                        "decision": self.decision,
                        "approvalRevision": revision,
                        "targetDigest": target,
                    },
                }));
            }
            _ => {}
        }
    }

    fn hello_and_attach(&mut self, session: &str) -> Value {
        let id = self.next_id();
        let hello = self.call(
            id,
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "windows-named-pipe",
            }),
            Duration::from_secs(30),
        );
        assert_eq!(hello["result"]["kind"], "hello", "{hello}");
        let instance = hello["result"]["instanceId"]
            .as_str()
            .expect("instance")
            .to_string();
        let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
        let id = self.next_id();
        let attach = self.call(
            id,
            "session.attach",
            json!({
                "identity": self.identity(session, &instance, epoch),
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
            Duration::from_secs(30),
        );
        assert_eq!(attach["result"]["kind"], "attach", "{attach}");
        json!({"instanceId": instance, "instanceEpoch": epoch})
    }

    fn identity(&self, session: &str, instance: &str, epoch: u64) -> Value {
        json!({
            "profileId": self.profile,
            "instanceId": instance,
            "instanceEpoch": epoch,
            "backendId": "backend:local-harness",
            "sessionId": session,
            "branchId": "branch:main",
        })
    }

    /// Submits one turn and drains until the turn terminal, or panics at the deadline:
    /// a turn that never terminates is the defect these tests exist for, so it must
    /// fail loudly instead of hanging the suite.
    fn run_turn(&mut self, scope: &Value, session: &str, timeout: Duration) -> Value {
        let instance = scope["instanceId"].as_str().expect("instance");
        let epoch = scope["instanceEpoch"].as_u64().expect("epoch");
        let id = self.next_id();
        let submit = self.call(
            id,
            "session.submit",
            json!({
                "identity": self.identity(session, instance, epoch),
                "submission": {
                    "submissionId": "submission:exec-1",
                    "payload": {"text": "run the scripted turn"},
                },
            }),
            Duration::from_secs(30),
        );
        assert_eq!(
            submit["result"]["receipt"]["status"], "accepted",
            "{submit}"
        );
        let deadline = Instant::now() + timeout;
        loop {
            if Instant::now() >= deadline {
                panic!(
                    "the turn never terminated within {timeout:?}; categories seen: {:?}",
                    self.events
                        .iter()
                        .map(|event| event["category"].as_str().unwrap_or("").to_string())
                        .collect::<Vec<_>>()
                );
            }
            let frame = match self.read_frame(Duration::from_millis(500)) {
                Some(frame) => frame,
                None => continue,
            };
            self.observe(&frame);
            if frame["method"] == "event"
                && frame["params"]["envelope"]["category"] == "turn_terminal"
            {
                return frame["params"]["envelope"]["payload"].clone();
            }
        }
    }

    fn categories(&self) -> Vec<String> {
        self.events
            .iter()
            .map(|event| event["category"].as_str().unwrap_or("").to_string())
            .collect()
    }

    fn payloads(&self, category: &str) -> Vec<Value> {
        self.events
            .iter()
            .filter(|event| event["category"] == category)
            .map(|event| event["payload"].clone())
            .collect()
    }

    fn shutdown(&mut self) {
        let id = self.next_id();
        let _ = self.call(
            id,
            "server.shutdown",
            json!({"owner": true}),
            Duration::from_secs(10),
        );
    }
}

// ---------------------------------------------------------------------------
// The reported defect
// ---------------------------------------------------------------------------

/// One scripted turn that runs `cmd /c <helper>`: an interpreter, so the ask comes from
/// the capability rule rather than from where the binary lives.
fn interpreter_turn(helper: &Path) -> Value {
    json!([
        {
            "toolCalls": [{
                "name": "exec.run",
                "arguments": {
                    "program": "cmd",
                    "args": ["/c", pet_kernel::paths::native_path(&display(helper))],
                },
            }],
            "finishReason": "tool_use",
        },
        {"text": "done", "finishReason": "stop"},
    ])
}

/// The exact reported case: one assistant message, two tool calls (`fs.write` then
/// `fs.list`). Before the fix the turn stopped dead after the first tool and the
/// client waited 45 s for a terminal that never came.
#[test]
fn a_turn_with_two_tool_calls_terminates_and_runs_both() {
    let root = temp_root("two-tools");
    let note = root.join("workspace").join("note.txt");
    let script = write_script(
        &root,
        json!([
            {
                "toolCalls": [
                    {"name": "fs.write", "arguments": {"path": display(&note), "content": "x"}},
                    {"name": "fs.list", "arguments": {"path": display(&root.join("workspace"))}},
                ],
                "finishReason": "tool_use",
            },
            {"text": "both tools ran", "finishReason": "stop"},
        ]),
    );
    let (mut server, mut client) = spawn(&root, &script, "allow");
    let scope = client.hello_and_attach("session:exec");
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(30));

    assert_eq!(
        terminal["terminalState"],
        "delivered_unverified",
        "the turn ends honestly: an answer was delivered, no criterion judged it, and both \
         tools succeeded so nothing in this turn failed: {terminal}\n{}",
        server_stderr(&root)
    );
    assert_eq!(
        terminal["reasonCodes"][0]["code"], "delivered_without_criteria",
        "the fifth state admits exactly one code: {terminal}"
    );
    assert!(
        terminal["verificationId"].is_null(),
        "nothing verified this turn, so the terminal names no verification: {terminal}"
    );
    let tool_names: Vec<String> = client
        .payloads("tool_call")
        .iter()
        .map(|payload| payload["toolName"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(
        tool_names,
        vec!["fs.write".to_string(), "fs.list".to_string()],
        "both calls in the message are dispatched, in order"
    );
    let outcomes: Vec<String> = client
        .payloads("tool_result")
        .iter()
        .map(|payload| payload["outcome"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(
        outcomes,
        vec!["succeeded".to_string(), "succeeded".to_string()],
        "both tools really ran; the second one used to be lost"
    );
    assert!(note.is_file(), "the first tool's side effect happened");
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// `exec.run` alone. Before the fix no `tool_call` was ever recorded for it, so the
/// tool never started and the turn hung. The call is now recorded and decided — and
/// when policy refuses it, the refusal is named instead of the process running.
#[test]
fn exec_run_is_recorded_and_decided_instead_of_hanging() {
    let root = temp_root("exec-run");
    let marker = root.join("workspace").join("marker.txt");
    let helper = root.join("workspace").join("write-marker.cmd");
    std::fs::write(&helper, "@echo off\r\necho exec-ran > marker.txt\r\n").expect("helper script");
    let script = write_script(
        &root,
        json!([
            {
                "toolCalls": [{
                    "name": "exec.run",
                    "arguments": {
                        "program": "cmd",
                        "args": ["/c", pet_kernel::paths::native_path(&display(&helper))],
                    },
                }],
                "finishReason": "tool_use",
            },
            {"text": "the command was handled", "finishReason": "stop"},
        ]),
    );
    let (mut server, mut client) = spawn(&root, &script, "allow");
    let scope = client.hello_and_attach("session:exec");
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(40));
    assert!(terminal["terminalState"].is_string(), "{terminal}");

    let calls = client.payloads("tool_call");
    assert_eq!(calls.len(), 1, "categories: {:?}", client.categories());
    assert_eq!(calls[0]["toolName"], "exec.run");
    assert_eq!(
        calls[0]["target"]["targetKind"], "process",
        "the target is still described as a process"
    );
    let decisions = client.payloads("permission_decision");
    assert_eq!(decisions.len(), 1, "categories: {:?}", client.categories());
    let results = client.payloads("tool_result");
    assert_eq!(results.len(), 1, "categories: {:?}", client.categories());
    assert_eq!(
        results[0]["pairState"], "paired",
        "the call is closed either way: {results:?}"
    );
    // `cmd.exe` lives under `C:/Windows`, so the sensitive-path guard asks, and this
    // process runs with `--approval allow` (non-interactive): the question has nobody
    // to answer it, so the honest outcome is an immediate, named refusal.
    assert_eq!(
        decisions[0]["decision"], "deny",
        "a system-directory program is refused under non-interactive policy: {decisions:?}"
    );
    assert_eq!(decisions[0]["hardGuard"]["verdict"], "ask", "{decisions:?}");
    assert_eq!(results[0]["outcome"], "not_started", "{results:?}");
    assert_eq!(results[0]["errorClass"], "permission_denied", "{results:?}");
    assert!(!marker.exists(), "a refused command never ran");
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// A system program that is *not* an interpreter runs under Yolo: where a binary lives
/// is not what makes a call sensitive. `where.exe` sits in `System32`, and the decision
/// record must show no sensitive-path ask for it — the location question belongs to
/// writes, the capability question to interpreters.
#[test]
fn a_non_interpreter_system_program_runs_under_yolo() {
    let root = temp_root("exec-run-ok");
    let target = if cfg!(windows) { "cmd.exe" } else { "sh" };
    let program = if cfg!(windows) { "where" } else { "which" };
    let script = write_script(
        &root,
        json!([
            {
                "toolCalls": [{
                    "name": "exec.run",
                    "arguments": {"program": program, "args": [target]},
                }],
                "finishReason": "tool_use",
            },
            {"text": "the command ran", "finishReason": "stop"},
        ]),
    );
    let (mut server, mut client) = spawn(&root, &script, "allow");
    let scope = client.hello_and_attach("session:exec");
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(60));
    assert!(terminal["terminalState"].is_string(), "{terminal}");

    let results = client.payloads("tool_result");
    assert_eq!(
        results.len(),
        1,
        "categories: {:?}\nstderr: {}",
        client.categories(),
        server_stderr(&root)
    );
    assert_eq!(
        results[0]["outcome"],
        "succeeded",
        "a non-interpreter program runs even though it lives in a system directory: \
         {results:?}\nstderr: {}",
        server_stderr(&root)
    );
    assert_eq!(results[0]["exitCode"], 0, "{results:?}");
    let decisions = client.payloads("permission_decision");
    let rules: Vec<String> = decisions
        .first()
        .and_then(|decision| decision["hardGuard"]["ruleIds"].as_array().cloned())
        .unwrap_or_default()
        .iter()
        .map(|value| value.as_str().unwrap_or("").to_string())
        .collect();
    assert!(
        !rules.iter().any(|rule| rule == "HG-SENS-PATH"),
        "a program's directory is not a sensitive-path write: {rules:?}"
    );
    assert!(
        !rules.iter().any(|rule| rule == "HG-EXEC-INTERPRETER"),
        "where/which is not an interpreter: {rules:?}"
    );
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// The interactive path, end to end: the ask reaches the client, the client allows, and
/// the command **runs**. `permission.md` P50 says an approval is the permission to enter
/// the execution point; treating the post-approval decision (`H=ask, C=allow → ask`) as a
/// denial threw the human's answer away and made every hard-guard ask unanswerable.
#[test]
fn an_approved_ask_runs_the_command() {
    let root = temp_root("exec-approved");
    let workspace = root.join("workspace");
    let marker = workspace.join("ran.txt");
    let helper = workspace.join("run.cmd");
    std::fs::write(
        &helper,
        format!(
            "@echo off
echo first-ran > {}
",
            pet_kernel::paths::native_path(&display(&marker))
        ),
    )
    .expect("helper");
    let script = write_script(&root, interpreter_turn(&helper));
    let (mut server, mut client) = spawn(&root, &script, "ask");
    let scope = client.hello_and_attach("session:exec");
    client.decision = "allow";
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(40));
    assert!(terminal["terminalState"].is_string(), "{terminal}");
    assert_eq!(client.approvals.len(), 1, "the ask travelled to the client");
    assert_eq!(
        client.approval_responses.len(),
        0,
        "the answer was accepted: {:?}",
        client.approval_responses
    );
    let decisions = client.payloads("permission_decision");
    assert_eq!(decisions.len(), 1, "{decisions:?}");
    assert_eq!(
        decisions[0]["hardGuard"]["verdict"], "ask",
        "the record still says a human was asked: {decisions:?}"
    );
    let rules: Vec<String> = decisions[0]["hardGuard"]["ruleIds"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .map(|value| value.as_str().unwrap_or("").to_string())
        .collect();
    assert!(
        rules.iter().any(|rule| rule == "HG-EXEC-INTERPRETER"),
        "the ask is about the capability, not the directory: {rules:?}"
    );
    assert!(
        decisions[0]["approval"].is_object(),
        "the approval block is recorded with the decision: {decisions:?}"
    );
    let results = client.payloads("tool_result");
    assert_eq!(
        results[0]["outcome"],
        "succeeded",
        "an approved ask runs: {results:?}
stderr: {}",
        server_stderr(&root)
    );
    assert_eq!(results[0]["exitCode"], 0, "{results:?}");
    assert!(
        marker.is_file(),
        "the approved command really ran: {}",
        marker.display()
    );
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// The other half of the same rule: the approval covers exactly the command it was asked
/// for. A denied answer starts nothing, and the ask itself is still a per-call binding
/// (arguments digest + revision), so approving one interpreter run never becomes a
/// standing shell whitelist.
#[test]
fn an_approval_covers_only_the_command_it_was_asked_for() {
    let root = temp_root("exec-denied");
    let workspace = root.join("workspace");
    let marker = workspace.join("ran.txt");
    let helper = workspace.join("run.cmd");
    std::fs::write(
        &helper,
        format!(
            "@echo off
echo should-not-run > {}
",
            pet_kernel::paths::native_path(&display(&marker))
        ),
    )
    .expect("helper");
    let script = write_script(&root, interpreter_turn(&helper));
    let (mut server, mut client) = spawn(&root, &script, "ask");
    let scope = client.hello_and_attach("session:exec");
    client.decision = "deny";
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(40));
    assert!(terminal["terminalState"].is_string(), "{terminal}");
    assert_eq!(client.approvals.len(), 1, "the ask travelled to the client");
    let asked = &client.approvals[0];
    assert!(
        asked["targetDigest"]
            .as_str()
            .unwrap_or("")
            .starts_with("sha256:"),
        "the ask is bound to the arguments digest: {asked}"
    );
    let results = client.payloads("tool_result");
    assert_eq!(results[0]["outcome"], "not_started", "{results:?}");
    assert_eq!(results[0]["errorClass"], "permission_denied", "{results:?}");
    assert!(
        !marker.exists(),
        "a denied command never ran: {}",
        marker.display()
    );
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// Cancellation between tool calls: the tool in flight is stopped and reaped, the
/// calls after it are never dispatched, and the model is not called again. Three
/// calls make the last one provable: its `tool_call` must not exist.
#[test]
fn a_cancel_mid_turn_does_not_start_the_remaining_tool_calls() {
    let root = temp_root("cancel-mid");
    let first = root.join("workspace").join("first.txt");
    let third = root.join("workspace").join("third.txt");
    let script = write_script(
        &root,
        json!([
            {
                "toolCalls": [
                    {"name": "fs.write", "arguments": {"path": display(&first), "content": "1"}},
                    {"name": "test.sleep", "arguments": {"ms": 8000}},
                    {"name": "fs.write", "arguments": {"path": display(&third), "content": "3"}},
                ],
                "finishReason": "tool_use",
            },
            {"text": "this must never be requested", "finishReason": "stop"},
        ]),
    );
    let (mut server, mut client) = spawn(&root, &script, "allow");
    let scope = client.hello_and_attach("session:exec");
    let instance = scope["instanceId"].as_str().expect("instance").to_string();
    let epoch = scope["instanceEpoch"].as_u64().expect("epoch");

    // Submit, wait for the sleeping tool to be in flight, then cancel.
    let id = client.next_id();
    let submit = client.call(
        id,
        "session.submit",
        json!({
            "identity": client.identity("session:exec", &instance, epoch),
            "submission": {"submissionId": "submission:exec-1", "payload": {"text": "three tools"}},
        }),
        Duration::from_secs(30),
    );
    assert_eq!(
        submit["result"]["receipt"]["status"], "accepted",
        "{submit}"
    );
    let started = Instant::now();
    let mut cancelled = false;
    let mut terminal: Option<Value> = None;
    while started.elapsed() < Duration::from_secs(30) {
        let Some(frame) = client.read_frame(Duration::from_millis(200)) else {
            continue;
        };
        client.observe(&frame);
        if !cancelled
            && client.events.iter().any(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "started"
                    && client.payloads("tool_call").len() == 2
            })
        {
            let id = client.next_id();
            let ack = client.call(
                id,
                "turn.cancel",
                json!({
                    "identity": client.identity("session:exec", &instance, epoch),
                    "reason": "user_stop",
                }),
                Duration::from_secs(15),
            );
            assert_eq!(ack["result"]["kind"], "cancel", "{ack}");
            cancelled = true;
        }
        if frame["method"] == "event" && frame["params"]["envelope"]["category"] == "turn_terminal"
        {
            terminal = Some(frame["params"]["envelope"]["payload"].clone());
            break;
        }
    }
    let terminal = terminal.expect("the cancelled turn still terminates");
    assert!(cancelled, "the cancel was issued while a tool was running");
    assert_eq!(terminal["terminalState"], "cancelled", "{terminal}");

    let calls: Vec<String> = client
        .payloads("tool_call")
        .iter()
        .map(|payload| payload["toolName"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(
        calls,
        vec!["fs.write".to_string(), "test.sleep".to_string()],
        "the third call is never dispatched after the cancel"
    );
    assert!(first.is_file(), "the first tool ran before the cancel");
    assert!(
        !third.exists(),
        "a call after the cancel has no side effect"
    );
    let results = client.payloads("tool_result");
    // Two facts, two rows, and they must not be confused for one another: the call that was
    // running when the stop arrived was reaped (`cancelled_quiescent`), and the call the
    // reply asked for but the turn never reached left a record of its own
    // (`not_started` / `unpaired_synthetic`, `contracts/turn-lifecycle.md` §3.1 tool state A).
    // The second row is what makes "never started" a fact on the record instead of an
    // absence — before it existed the store reported a reply that asked for one fewer call
    // than it did.
    assert_eq!(
        results.len(),
        3,
        "the first call succeeded, the second was reaped, the third was never started: \
         {results:?}"
    );
    let interrupted = results
        .iter()
        .find(|payload| payload["operationId"] == json!("operation:exec-1-1-2"))
        .expect("the interrupted tool has its own row");
    assert_eq!(
        interrupted["outcome"],
        json!("cancelled_quiescent"),
        "the interrupted tool is reported as reaped, not as never started: {results:?}"
    );
    let never_started = results
        .iter()
        .find(|payload| payload["operationId"] == json!("operation:exec-1-1-3"))
        .expect("the call the turn never reached still leaves a record");
    assert_eq!(never_started["outcome"], json!("not_started"));
    assert_eq!(never_started["pairState"], json!("unpaired_synthetic"));
    assert_eq!(never_started["errorClass"], json!("cancelled"));
    let model_messages = client.payloads("model_message").len();
    assert_eq!(
        model_messages, 1,
        "the model is not called again after a cancel"
    );
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}

/// The authoritative record of one store: `(turnId, sessionId, terminalState)`.
fn turn_states(root: &Path) -> Vec<(String, String, Option<String>)> {
    let database = root.join("store").join("harness.sqlite3");
    assert!(database.is_file(), "no store at {}", database.display());
    let connection = rusqlite::Connection::open_with_flags(
        &database,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("open the store read-only");
    let mut statement = connection
        .prepare("SELECT turn_id, session_id, terminal_state FROM turns ORDER BY turn_id")
        .expect("prepare");
    statement
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .expect("query")
        .collect::<Result<Vec<_>, _>>()
        .expect("rows")
}

/// A turn cancelled while an approval is pending must leave nothing behind for the next
/// process: the approval registry is in memory, the turn's terminal is on disk, and a
/// restart has nothing to recover. This is the restart half of the pending-approval
/// leak: the entry used to survive the turn (in that process) and count against the
/// quota, and the only thing a restart could do about it was hide it.
#[test]
fn a_cancelled_approval_leaves_nothing_for_the_next_process() {
    let root = temp_root("approval-cancel-restart");
    let workspace = root.join("workspace");
    let marker = workspace.join("ran.txt");
    let helper = workspace.join("run.cmd");
    std::fs::write(
        &helper,
        format!(
            "@echo off\r\necho ran > {}\r\n",
            pet_kernel::paths::native_path(&display(&marker))
        ),
    )
    .expect("helper");
    let script = write_script(&root, interpreter_turn(&helper));

    // Process 1: the ask goes out, the client never answers, the turn is cancelled.
    {
        let (mut server, mut client) = spawn(&root, &script, "ask");
        let scope = client.hello_and_attach("session:exec");
        client.answer_approvals = false;
        let instance = scope["instanceId"].as_str().expect("instance").to_string();
        let epoch = scope["instanceEpoch"].as_u64().expect("epoch");
        let id = client.next_id();
        let submit = client.call(
            id,
            "session.submit",
            json!({
                "identity": client.identity("session:exec", &instance, epoch),
                "submission": {"submissionId": "submission:cancel-1", "payload": {"text": "run it"}},
            }),
            Duration::from_secs(30),
        );
        assert_eq!(
            submit["result"]["receipt"]["status"], "accepted",
            "{submit}"
        );
        // Wait for the ask to arrive, then cancel while it is still pending.
        let deadline = Instant::now() + Duration::from_secs(20);
        while client.approvals.is_empty() && Instant::now() < deadline {
            if let Some(frame) = client.read_frame(Duration::from_millis(200)) {
                client.observe(&frame);
            }
        }
        assert_eq!(client.approvals.len(), 1, "the ask must reach the client");
        let id = client.next_id();
        let ack = client.call(
            id,
            "turn.cancel",
            json!({
                "identity": client.identity("session:exec", &instance, epoch),
                "reason": "user_stop",
            }),
            Duration::from_secs(15),
        );
        assert_eq!(ack["result"]["kind"], "cancel", "{ack}");
        // The terminal arrives even though an approval was pending.
        let deadline = Instant::now() + Duration::from_secs(30);
        let mut terminal: Option<Value> = None;
        while terminal.is_none() && Instant::now() < deadline {
            if let Some(frame) = client.read_frame(Duration::from_millis(200)) {
                client.observe(&frame);
                if frame["method"] == "event"
                    && frame["params"]["envelope"]["category"] == "turn_terminal"
                {
                    terminal = Some(frame["params"]["envelope"]["payload"].clone());
                }
            }
        }
        let terminal = terminal.expect("the cancelled turn still terminates");
        assert_eq!(terminal["terminalState"], "cancelled", "{terminal}");
        client.shutdown();
        let _ = server.child.wait();
    }

    // Process 2 on the same store: nothing to recover, and the tool still asks.
    let (mut server, mut client) = spawn(&root, &script, "ask");
    let scope = client.hello_and_attach("session:exec");
    let stderr = server_stderr(&root);
    assert!(
        !stderr.contains("recovered"),
        "the cancelled turn was left open for recovery:\n{stderr}"
    );
    let states = turn_states(&root);
    assert_eq!(
        states
            .iter()
            .filter(|(_, _, state)| state.as_deref() == Some("cancelled"))
            .count(),
        1,
        "the cancelled turn must be on disk as cancelled: {states:?}"
    );
    assert!(
        states.iter().all(|(_, _, state)| state.is_some()),
        "no turn may be left without a terminal state: {states:?}"
    );

    // The quota cannot have been poisoned: this process still asks, and answering yes
    // runs the command.
    client.decision = "allow";
    let terminal = client.run_turn(&scope, "session:exec", Duration::from_secs(40));
    assert!(terminal["terminalState"].is_string(), "{terminal}");
    assert_eq!(
        client.approvals.len(),
        1,
        "a fresh process must still ask for approval: {:?}",
        client.approvals
    );
    let results = client.payloads("tool_result");
    assert_eq!(results[0]["outcome"], "succeeded", "{results:?}");
    assert!(marker.is_file(), "the approved command ran");
    client.shutdown();
    let _ = server.child.wait();
    let _ = std::fs::remove_dir_all(&root);
}
