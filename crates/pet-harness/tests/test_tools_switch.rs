//! The test surface is a construction choice, never a runtime one.
//!
//! `pet-tools` keeps `test.sleep` out of `registry()` (H0-B14/F15): a probe whose only
//! job is to hold a turn open for a cancel is not a capability a production turn may
//! name. The tests that *do* need it therefore have to say so, and they do it in two
//! different ways depending on how they build the harness:
//!
//! * in-process — `pet_tools::test_registry(...)` instead of `pet_tools::registry(...)`;
//! * out-of-process — the binary gets `--test-tools` on its own command line.
//!
//! These two tests are the negative and positive halves of that switch. The negative
//! half also sets `PET_HARNESS_TEST_TOOLS=1` in the child's environment: that variable
//! is the shape H0-B14 removed (an implicit switch nobody could see from the command
//! line, and a comment claiming it existed while no code read it), so a build that
//! reintroduces it must fail here rather than pass silently.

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
        "pet-harness-test-tools-{label}-{}-{}",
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

/// One turn that names the probe, then one that answers: the second turn is only
/// reachable when the first tool call produced a result the model can read.
fn write_script(root: &Path) -> PathBuf {
    let path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "toolCalls": [{"name": "test.sleep", "arguments": {"ms": 5}}],
                "finishReason": "tool_use",
            },
            {"text": "the probe answered", "finishReason": "stop"},
        ],
    });
    std::fs::write(
        &path,
        serde_json::to_string_pretty(&body).expect("script json"),
    )
    .expect("script file");
    path
}

/// Spawns the real binary. `extra` carries the flag under test; `environment` carries
/// any implicit switch a build might have grown behind the operator's back.
fn spawn(
    root: &Path,
    script: &Path,
    extra: &[&str],
    environment: &[&str],
) -> (ServerProcess, Client) {
    let profile = profile_for(root);
    let mut command = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")));
    command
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
        .arg("allow")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ));
    for arg in extra {
        command.arg(arg);
    }
    for name in environment {
        command.env(name, "1");
    }
    let mut child = command.spawn().expect("spawn pet-harness --stdio");
    let stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    (
        ServerProcess { child },
        Client {
            stdin,
            reader: BufReader::new(stdout),
            pending: None,
            next_id: 1,
            events: Vec::new(),
            profile,
        },
    )
}

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
}

struct Client {
    stdin: ChildStdin,
    reader: BufReader<ChildStdout>,
    pending: Option<Value>,
    next_id: u64,
    events: Vec<Value>,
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
        if frame["method"] == json!("event") && frame["params"]["class"] == json!("durable") {
            self.events.push(frame["params"]["envelope"].clone());
        }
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

    /// Submits one turn and drains until its terminal, collecting durable events.
    fn run_turn(&mut self, scope: &Value, session: &str, timeout: Duration) -> Value {
        let instance = scope["instanceId"].as_str().expect("instance").to_string();
        let epoch = scope["instanceEpoch"].as_u64().expect("epoch");
        let id = self.next_id();
        let submit = self.call(
            id,
            "session.submit",
            json!({
                "identity": self.identity(session, &instance, epoch),
                "submission": {
                    "submissionId": "submission:test-tools-1",
                    "payload": {"text": "hold the turn open for a moment"},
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
                    self.categories()
                );
            }
            let frame = match self.read_frame(Duration::from_millis(200)) {
                Some(frame) => frame,
                None => continue,
            };
            if frame["method"] == json!("event")
                && frame["params"]["envelope"]["category"] == json!("turn_terminal")
            {
                let payload = frame["params"]["envelope"]["payload"].clone();
                self.observe(&frame);
                return payload;
            }
            self.observe(&frame);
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
            .filter(|event| event["category"] == json!(category))
            .map(|event| event["payload"].clone())
            .collect()
    }
}

/// Without the flag the probe is not a tool the turn can name, and an implicit switch
/// in the environment does not change that (that is the `PET_HARNESS_TEST_TOOLS` shape
/// H0-B14 removed).
///
/// The refusal does not make the turn a failure: the model was told which tool it named
/// and that nothing ran, then answered, and no criterion judged the answer. That is the
/// fifth terminal (`delivered_unverified · delivered_without_criteria`), not `failed`.
#[test]
fn a_production_server_refuses_the_test_probe_whatever_the_environment_says() {
    let root = temp_root("denied");
    let script = write_script(&root);
    let (_server, mut client) = spawn(&root, &script, &[], &["PET_HARNESS_TEST_TOOLS"]);
    let scope = client.hello_and_attach("session:test-tools-denied");
    let terminal = client.run_turn(&scope, "session:test-tools-denied", Duration::from_secs(60));

    let results = client.payloads("tool_result");
    assert_eq!(
        results.len(),
        1,
        "one call produced one result: {results:?}"
    );
    let summary = results[0]["summary"].as_str().unwrap_or("");
    assert!(
        summary.contains("unknown tool") && summary.contains("test.sleep"),
        "a production turn must not be able to name the probe, and the refusal must say \
         which tool it refused: {summary:?}\nserver stderr: {}",
        server_stderr(&root)
    );
    assert_eq!(
        results[0]["outcome"],
        json!("not_started"),
        "a tool the registry does not hold never started: {results:?}"
    );
    assert_eq!(
        results[0]["errorClass"],
        json!("invalid_input"),
        "an unknown tool name is a request the harness cannot accept, not a permission or \
         cancel fact: {results:?}\nserver stderr: {}",
        server_stderr(&root)
    );
    assert_eq!(
        results[0]["pairState"],
        json!("unpaired_synthetic"),
        "nothing was dispatched (no tool_call, no intent), so the refusal is the synthetic \
         half of the pair: {results:?}"
    );
    assert_eq!(
        terminal["terminalState"],
        json!("delivered_unverified"),
        "an answer was delivered after the harness refused an unknown tool, and no criterion \
         judged it, so the legal fifth state is the honest terminal: {terminal}"
    );
    let codes: Vec<&str> = terminal["reasonCodes"]
        .as_array()
        .expect("reasonCodes array")
        .iter()
        .map(|reason| reason["code"].as_str().unwrap_or(""))
        .collect();
    assert_eq!(
        codes,
        vec!["delivered_without_criteria"],
        "the fifth state's only admitted reason code: {terminal}"
    );
    assert!(
        terminal.get("verificationId").is_some(),
        "the key must be there saying null, not missing: {terminal}"
    );
    assert!(
        terminal["verificationId"].is_null(),
        "nothing independently verified this turn, stated explicitly: {terminal}"
    );
    assert_eq!(
        terminal["quiescence"]["sideEffectUnknown"],
        json!(false),
        "the refused call never started, so no side effect is unknown: {terminal}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// With the flag the operator asked for the test surface, so the same turn runs the
/// probe for real: a `tool_result` that is not `not_started` and no "unknown tool" on
/// the wire.
#[test]
fn the_explicit_flag_is_what_offers_the_probe() {
    let root = temp_root("offered");
    let script = write_script(&root);
    let (_server, mut client) = spawn(&root, &script, &["--test-tools"], &[]);
    let scope = client.hello_and_attach("session:test-tools-offered");
    let _terminal = client.run_turn(
        &scope,
        "session:test-tools-offered",
        Duration::from_secs(60),
    );

    let calls = client.payloads("tool_call");
    let names: Vec<String> = calls
        .iter()
        .map(|payload| payload["toolName"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(
        names,
        vec!["test.sleep".to_string()],
        "--test-tools did not put the probe on the wire: {calls:?}\nserver stderr: {}",
        server_stderr(&root)
    );
    let results = client.payloads("tool_result");
    assert_eq!(
        results.len(),
        1,
        "one call produced one result: {results:?}"
    );
    assert_eq!(
        results[0]["outcome"],
        json!("succeeded"),
        "the probe ran under --test-tools: {results:?}\nserver stderr: {}",
        server_stderr(&root)
    );
    let summary = results[0]["summary"].as_str().unwrap_or("");
    assert!(
        !summary.contains("unknown tool"),
        "the probe was still refused with the flag set: {summary:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The flag is on the operator-facing surface, not a secret: `help` lists it next to
/// the other serve flags. A switch nobody can find is how the previous implicit one
/// stayed invisible.
#[test]
fn the_help_lists_the_test_tools_flag() {
    let output = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")))
        .arg("help")
        .output()
        .expect("run pet-harness help");
    let text = String::from_utf8_lossy(&output.stdout).to_string();
    assert!(
        text.contains("--test-tools"),
        "`pet-harness help` must document the flag that offers the test surface:\n{text}"
    );
    // It belongs to `serve` (and `run`), not to the read-only subcommands: the line it
    // appears on is the one that starts with `pet-harness serve`.
    let line = text
        .lines()
        .find(|line| line.contains("--test-tools"))
        .expect("the flag's usage line");
    assert!(
        line.contains("pet-harness serve"),
        "the flag must be documented on the `serve` usage line, got {line:?}"
    );
}

const RPC_GATE_GUARD_SECS: u64 = 30;
const RPC_GATE_HOLD_MS: u64 = 1_500;

#[derive(Default)]
struct RpcGateState {
    active: usize,
    max_active: usize,
    armed: usize,
    released: bool,
    all_armed_before_release: bool,
}

/// Spawns the real `serve` process with no parallel-read flag or config override: `LoopConfig`
/// comes from `build_config` → `HarnessConfig::new` → `LoopConfig::default()`. Two real
/// `test.gate` calls in one reply must both be inside their bodies before either is released.
#[test]
fn production_rpc_server_defaults_to_parallel_read_only_tool_batches() {
    use std::net::TcpListener;
    use std::sync::{Arc, Condvar, Mutex};

    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback gate listener");
    let port = listener.local_addr().expect("gate port").port();
    let shared = Arc::new((Mutex::new(RpcGateState::default()), Condvar::new()));

    let server_shared = Arc::clone(&shared);
    let gate_server = std::thread::spawn(move || {
        let mut handlers = Vec::new();
        for _ in 0..2 {
            let (mut stream, _) = listener.accept().expect("accept gate connection");
            stream
                .set_read_timeout(Some(Duration::from_secs(RPC_GATE_GUARD_SECS)))
                .expect("read timeout");
            let shared = Arc::clone(&server_shared);
            handlers.push(std::thread::spawn(move || {
                use std::io::{Read, Write};
                let mut head = [0u8; 6];
                stream.read_exact(&mut head).expect("read armed line");
                assert_eq!(&head, b"armed\n");
                let (lock, condvar) = &*shared;
                let mut guard = lock.lock().expect("gate state");
                guard.active += 1;
                guard.max_active = guard.max_active.max(guard.active);
                guard.armed += 1;
                if guard.armed == 2 {
                    guard.all_armed_before_release = true;
                    guard.released = true;
                    condvar.notify_all();
                } else {
                    let (next_guard, _) = condvar
                        .wait_timeout_while(guard, Duration::from_millis(RPC_GATE_HOLD_MS), |s| {
                            !s.released
                        })
                        .expect("wait for sibling gate");
                    guard = next_guard;
                    if !guard.released {
                        guard.released = true;
                        condvar.notify_all();
                    }
                }
                drop(guard);
                stream.write_all(b"1").expect("write release byte");
                let mut extra = [0u8; 1];
                let _ = stream.read(&mut extra);
                shared.0.lock().expect("gate state").active -= 1;
            }));
        }
        for handler in handlers {
            handler.join().expect("gate handler joins");
        }
    });

    let root = temp_root("rpc-default-parallel");
    let script_path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "toolCalls": [
                    {"name": "test.gate", "arguments": {"port": port}},
                    {"name": "test.gate", "arguments": {"port": port}}
                ],
                "finishReason": "tool_use",
            },
            {"text": "both gates answered", "finishReason": "stop"},
        ],
    });
    std::fs::write(&script_path, serde_json::to_string_pretty(&body).unwrap())
        .expect("script file");

    let (_server, mut client) = spawn(&root, &script_path, &["--test-tools"], &[]);
    let scope = client.hello_and_attach("session:rpc-default-parallel");
    let started = Instant::now();
    let terminal = client.run_turn(
        &scope,
        "session:rpc-default-parallel",
        Duration::from_secs(60),
    );
    let elapsed = started.elapsed();
    gate_server.join().expect("gate server joins");

    let state = shared.0.lock().expect("gate state");
    eprintln!(
        "RPC_GATE_EVIDENCE elapsed_ms={} max_active={} all_armed_before_release={}",
        elapsed.as_millis(),
        state.max_active,
        state.all_armed_before_release
    );
    assert!(
        state.all_armed_before_release,
        "both gate calls entered execute before either released"
    );
    assert_eq!(state.max_active, 2);
    drop(state);

    assert_eq!(terminal["terminalState"], json!("delivered_unverified"));
    let calls = client.payloads("tool_call");
    assert_eq!(calls.len(), 2);
    let results = client.payloads("tool_result");
    assert_eq!(results.len(), 2);
    for (index, result) in results.iter().enumerate() {
        assert_eq!(result["outcome"], json!("succeeded"), "{result}");
        assert_eq!(result["pairState"], json!("paired"), "{result}");
        assert_eq!(
            result["operationId"], calls[index]["operationId"],
            "each result pairs with the operation id of its own tool_call"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
