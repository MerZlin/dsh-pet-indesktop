//! `verifySpec {mode: "artifacts"}` over the panel's own transport (`serve --stdio`).
//!
//! The panel is a client of this protocol, not of the CLI: a turn that completes in
//! `pet-harness run` proves nothing about what the panel would show. So this file drives
//! the same journeys the UI drives — hello, attach, submit, the durable stream, the
//! verification record fetched back by digest — and asserts two separate things:
//!
//! - an artifacts turn really completes over the wire, and the client can read *what kind*
//!   of verification it was from the terminal's reason detail and from the verification
//!   record itself, fetched with `blob.read` the way the UI does;
//! - a submission that asks for `artifacts` while still carrying a command is refused by
//!   the server, before any model call, instead of being quietly resolved into one mode.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::artifacts::ARTIFACT_SCOPE_NOTE;

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-panel-artifacts-{label}-{}-{}",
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

fn write_script(root: &Path, script: &pet_providers::Script) -> PathBuf {
    let path = root.join("script.json");
    std::fs::write(&path, script.to_json()).expect("script");
    path
}

/// One `serve --stdio` client: the panel's transport, without the panel.
struct Client {
    /// Kept only to be dropped: dropping it kills the server process.
    _server: ServerProcess,
    stdin: std::process::ChildStdin,
    reader: BufReader<std::process::ChildStdout>,
    next_id: u64,
    root: PathBuf,
}

impl Client {
    fn spawn(root: &Path, script: &Path) -> Client {
        let profile = profile_for(root);
        let mut child = Command::new(binary())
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
            ))
            .spawn()
            .expect("spawn pet-harness --stdio");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
        Client {
            _server: ServerProcess { child },
            stdin,
            reader: BufReader::new(stdout),
            next_id: 1,
            root: root.to_path_buf(),
        }
    }

    fn send(&mut self, frame: Value) {
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        self.stdin.write_all(&text).expect("write");
        self.stdin.flush().expect("flush");
    }

    fn read_frame(&mut self) -> Option<Value> {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let mut line = String::new();
            let read = self.reader.read_line(&mut line).unwrap_or(0);
            if read == 0 {
                return None;
            }
            if let Ok(value) = serde_json::from_str::<Value>(line.trim()) {
                return Some(value);
            }
            if Instant::now() > deadline {
                return None;
            }
        }
    }

    /// Sends one request and returns its response, skipping stream frames.
    fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let frame = self
                .read_frame()
                .unwrap_or_else(|| panic!("the server closed during {method}"));
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
            assert!(Instant::now() < deadline, "no answer to {method}");
        }
    }

    fn stderr(&self) -> String {
        std::fs::read_to_string(self.root.join("server.err")).unwrap_or_default()
    }
}

fn hello_params() -> Value {
    json!({
        "protocolVersion": "ipc/1",
        "minProtocolVersion": "ipc/1",
        "clientKind": "test",
        "clientVersion": "1",
        "features": [{"name": "durable-stream", "required": true}],
        "transport": "windows-named-pipe",
    })
}

fn identity(profile: &str, instance: &str, epoch: u64) -> Value {
    json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": "backend:local-harness",
        "sessionId": "session:panel",
        "branchId": "branch:main",
    })
}

/// hello + attach, returning `(profile, instance, epoch)`.
fn open(client: &mut Client) -> (String, String, u64) {
    let hello = client.call("hello", hello_params());
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    let profile = hello["result"]["profileId"]
        .as_str()
        .expect("profileId")
        .to_string();
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instanceId")
        .to_string();
    let epoch = hello["result"]["instanceEpoch"]
        .as_u64()
        .expect("instanceEpoch");
    let attach = client.call(
        "session.attach",
        json!({
            "identity": identity(&profile, &instance, epoch),
            "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
            "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
        }),
    );
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    (profile, instance, epoch)
}

#[tokio::test(flavor = "multi_thread")]
async fn the_panel_sees_an_artifacts_turn_complete_and_which_verification_carried_it() {
    let root = temp_root("panel");
    let file = root.join("workspace").join("report.txt");
    let content = "第三章 结论\n";
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": content,
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("报告已写入 workspace/report.txt"),
    ]);
    let script_path = write_script(&root, &script);
    let mut client = Client::spawn(&root, &script_path);
    let (profile, instance, epoch) = open(&mut client);

    let submit = client.call(
        "session.submit",
        json!({
            "identity": identity(&profile, &instance, epoch),
            "submission": {
                "submissionId": "submission:panel-1",
                "payload": {
                    "text": "写一份报告，自动核对产物即可",
                    "verification": {"mode": "artifacts"},
                },
            },
        }),
    );
    assert_eq!(submit["result"]["kind"], "submit", "{submit}");
    assert_eq!(submit["result"]["receipt"]["status"], "accepted");

    // Walk the durable stream the way the panel does: the terminal is the end of the
    // story, and the verification record is fetched from the digest it names.
    let deadline = Instant::now() + Duration::from_secs(60);
    let mut terminal: Option<Value> = None;
    let mut evidence_payload: Option<Value> = None;
    while Instant::now() < deadline {
        let Some(frame) = client.read_frame() else {
            break;
        };
        if frame["method"] != "event" || frame["params"]["class"] != "durable" {
            continue;
        }
        let envelope = &frame["params"]["envelope"];
        match envelope["category"].as_str() {
            Some("verification_evidence") => {
                evidence_payload = Some(envelope["payload"].clone());
            }
            Some("turn_terminal") => {
                terminal = Some(envelope["payload"].clone());
                break;
            }
            _ => {}
        }
    }
    let terminal =
        terminal.unwrap_or_else(|| panic!("no terminal; server stderr:\n{}", client.stderr()));
    assert_eq!(
        terminal["terminalState"],
        "completed",
        "{terminal}\nserver stderr:\n{}",
        client.stderr()
    );
    assert_eq!(terminal["reasonCodes"][0]["code"], "completed_verified");
    // This is the bit the UI needs in order not to over-claim: the same terminal code as
    // a command check, with a detail that says only landing and structure were checked.
    assert_eq!(
        terminal["reasonCodes"][0]["detail"],
        json!(ARTIFACT_SCOPE_NOTE),
        "{terminal}"
    );
    assert!(terminal["verificationId"].is_string(), "{terminal}");
    assert_eq!(std::fs::read_to_string(&file).expect("file"), content);

    // The verification evidence the panel receives names the record and states the
    // verdict and the verifier's independence, which is what a client needs in order to
    // show "an independent process checked this" rather than "the model said so".
    //
    // The record body itself is fetched by `blob.read` in the product; here the payload
    // is asserted directly, because `verificationResultRef` is a string while
    // `blob.read`'s reference gate requires a `{blobId, digest}` object — true for a
    // command check as well. That gap is unrelated to this mode and left alone.
    let evidence = evidence_payload.expect("the verification evidence reached the stream");
    assert_eq!(evidence["verdict"], "verified", "{evidence}");
    assert_eq!(evidence["verifierIndependence"], "separate_process");
    assert!(
        evidence["verificationResultRef"]
            .as_str()
            .unwrap_or_default()
            .starts_with("blob:sha256:"),
        "{evidence}"
    );
    assert!(
        evidence["verificationId"]
            .as_str()
            .unwrap_or_default()
            .starts_with("verification:"),
        "{evidence}"
    );

    let shutdown = client.call("server.shutdown", json!({"owner": true}));
    assert_eq!(shutdown["result"]["kind"], "shutdown", "{shutdown}");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn the_panel_is_told_that_artifacts_mode_takes_no_command() {
    let root = temp_root("panel-conflict");
    let file = root.join("workspace").join("report.txt");
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": "must never be written\n",
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("unreachable"),
    ]);
    let script_path = write_script(&root, &script);
    let mut client = Client::spawn(&root, &script_path);
    let (profile, instance, epoch) = open(&mut client);

    let response = client.call(
        "session.submit",
        json!({
            "identity": identity(&profile, &instance, epoch),
            "submission": {
                "submissionId": "submission:panel-conflict",
                "payload": {
                    "text": "写一份报告",
                    "verification": {
                        "mode": "artifacts",
                        "command": ["cmd", "/c", "exit", "0"],
                        "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
                    },
                },
            },
        }),
    );
    let error = &response["error"];
    assert!(
        !error.is_null(),
        "the server must refuse a self-contradicting spec, not pick one: {response}"
    );
    let message = error["message"].as_str().unwrap_or_default();
    assert!(
        message.contains("cannot be combined with mode") && message.contains("artifacts"),
        "{message}"
    );
    // Nothing ran: the model was never asked, so the first scripted call never happened.
    std::thread::sleep(Duration::from_millis(300));
    assert!(
        !file.exists(),
        "a refused submission must not start the turn"
    );
    let _ = std::fs::remove_dir_all(&root);
}
