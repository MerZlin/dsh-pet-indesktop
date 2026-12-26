//! A session with no workspace identity still gets `schedule.*` when the host
//! advertises `scheduleHost.v1`, and only then.
//!
//! The regression is the engine binding gate (`workspace_id` empty used to disable
//! the host binding for every turn). These tests drive real RPC frames against a
//! real harness and, in the process test, the real `pet-harness serve --stdio`
//! binary. The host here is a small responder that mirrors the product contract:
//! `scope=global` notify is accepted without a workspace, `scope=workspace` is
//! refused because there is no workspace to own it.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader as AsyncBufReader};

use pet_harness::{Harness, HarnessConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const TASK_ID: &str = "0123456789abcdef0123456789abcdef";
const GLOBAL_TEXT: &str = "喝水";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-schedule-no-workspace-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn schedule_create(action: &str, scope: &str, text: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "schedule.create".into(),
        arguments: json!({
            "action": action,
            "scope": scope,
            "text": text,
            "title": "喝水提醒",
            "when": 10,
        }),
        delay_ms: None,
    }
}

fn schedule_receipt(params: &Value) -> Value {
    let arguments = &params["arguments"];
    if arguments["scope"] == "global" && arguments["action"] == "notify" {
        json!({"status": "created", "task_id": TASK_ID, "next_at": "2026-12-16T00:00:10Z"})
    } else {
        json!({"status": "denied", "code": "workspace_required"})
    }
}

fn write_script(root: &Path, turns: Value) -> PathBuf {
    let path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": turns,
    });
    std::fs::write(&path, serde_json::to_string_pretty(&body).expect("script")).expect("script");
    path
}

fn provider_script(turns: Vec<ScriptedTurn>) -> Arc<ScriptedProvider> {
    Arc::new(ScriptedProvider::new(Script::new(turns)))
}

async fn rpc_client(
    harness: &Arc<Harness>,
) -> (
    tokio::io::WriteHalf<tokio::io::DuplexStream>,
    tokio::io::Lines<AsyncBufReader<tokio::io::ReadHalf<tokio::io::DuplexStream>>>,
    tokio::task::JoinHandle<std::io::Result<()>>,
) {
    let server = harness.clone().server();
    let (client, peer) = tokio::io::duplex(65_536);
    let served = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
    let (reader, writer) = tokio::io::split(client);
    (writer, AsyncBufReader::new(reader).lines(), served)
}

async fn send(writer: &mut tokio::io::WriteHalf<tokio::io::DuplexStream>, frame: &Value) {
    writer
        .write_all(format!("{frame}\n").as_bytes())
        .await
        .expect("write frame");
    writer.flush().await.expect("flush frame");
}

async fn read_frame(
    lines: &mut tokio::io::Lines<AsyncBufReader<tokio::io::ReadHalf<tokio::io::DuplexStream>>>,
) -> Value {
    let line = tokio::time::timeout(Duration::from_secs(15), lines.next_line())
        .await
        .expect("a frame arrived within the budget")
        .expect("the stream stayed open")
        .expect("a frame line");
    serde_json::from_str(&line).unwrap_or_else(|error| panic!("frame is not JSON: {error}: {line}"))
}

async fn frames_channel(
    mut lines: tokio::io::Lines<AsyncBufReader<tokio::io::ReadHalf<tokio::io::DuplexStream>>>,
) -> tokio::sync::mpsc::UnboundedReceiver<Value> {
    let (tx, rx) = tokio::sync::mpsc::unbounded_channel();
    tokio::spawn(async move {
        while let Ok(Some(line)) = lines.next_line().await {
            if let Ok(frame) = serde_json::from_str::<Value>(&line) {
                if tx.send(frame).is_err() {
                    break;
                }
            }
        }
    });
    rx
}

fn turn_terminal_payload(harness: &Harness, identity: &pet_kernel::Identity) -> Option<Value> {
    harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap_or_default()
        .iter()
        .rev()
        .find(|event| event.category == pet_kernel::event::Category::TurnTerminal)
        .map(|event| event.payload.clone())
}

fn hello_frame(features: Value) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "clientKind": "test",
            "clientVersion": "schedule-no-workspace",
            "transport": {"kind": "stdio"},
            "features": features,
        }
    })
}

struct RpcScheduleOutcome {
    requests: Vec<Value>,
    accepted_responses: usize,
    offered: Vec<String>,
    tool_results: Vec<String>,
    terminal: Value,
}

/// Drives one real RPC turn over a duplex pair against a real harness with an
/// empty workspace id: hello, submit, answer every `scheduleHost.request` with
/// the contract's global-notify/workspace-refusal receipts, and wait for the
/// terminal event.
async fn run_schedule_rpc(
    harness: &Arc<Harness>,
    provider: &Arc<ScriptedProvider>,
    submission_id: &str,
    text: &str,
) -> RpcScheduleOutcome {
    let (mut writer, mut lines, served) = rpc_client(harness).await;
    send(
        &mut writer,
        &hello_frame(json!([{"name": "scheduleHost.v1", "required": true}])),
    )
    .await;
    let hello = read_frame(&mut lines).await;
    assert!(
        hello["result"]["featuresAccepted"]
            .as_array()
            .is_some_and(|features| features.iter().any(|feature| feature == "scheduleHost.v1")),
        "the connection has to accept scheduleHost.v1 for this test to mean anything: {hello}"
    );
    assert_eq!(
        hello["result"]["workspaceId"], "",
        "this is the no-workspace case: {hello}"
    );
    let mut frames = frames_channel(lines).await;

    let identity = harness.instance_identity();
    send(
        &mut writer,
        &json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session.submit",
            "params": {
                "identity": identity.to_value(),
                "submission": {
                    "submissionId": submission_id,
                    "payload": {
                        "text": text,
                        "sourceKind": "ui"
                    }
                }
            }
        }),
    )
    .await;

    let mut requests: Vec<Value> = Vec::new();
    let mut response_id = 3u64;
    let mut pending_responses = 0usize;
    let mut accepted_responses = 0usize;
    let mut submitted = false;
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        while let Ok(frame) = frames.try_recv() {
            if frame["id"] == 2 {
                assert!(frame.get("error").is_none(), "submit failed: {frame}");
                submitted = true;
                continue;
            }
            if frame["method"] == "scheduleHost.request" {
                let params = frame["params"].clone();
                requests.push(params.clone());
                let receipt = schedule_receipt(&params);
                send(
                    &mut writer,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": response_id,
                        "method": "scheduleHost.respond",
                        "params": {
                            "identity": params["identity"],
                            "receipt": receipt
                        }
                    }),
                )
                .await;
                pending_responses += 1;
                response_id += 1;
                continue;
            }
            if frame["id"].as_u64().is_some_and(|id| id >= 3) {
                assert!(
                    frame.get("error").is_none(),
                    "scheduleHost.respond failed: {frame}"
                );
                assert_eq!(frame["result"]["accepted"], true, "{frame}");
                pending_responses = pending_responses.saturating_sub(1);
                accepted_responses += 1;
                continue;
            }
        }
        if turn_terminal_payload(harness, &identity).is_some()
            && pending_responses == 0
            && submitted
        {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "the turn did not finish: requests={requests:?} submitted={submitted} pending={pending_responses}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(submitted, "session.submit must answer before the turn ends");
    let terminal = turn_terminal_payload(harness, &identity).expect("a terminal");

    let provider_requests = provider.requests();
    assert!(
        !provider_requests.is_empty(),
        "the model was asked at least once"
    );
    let offered: Vec<String> = provider_requests[0]
        .tools
        .iter()
        .map(|tool| tool.name.clone())
        .collect();
    let tool_results: Vec<String> = provider_requests
        .iter()
        .flat_map(|request| {
            request
                .messages
                .iter()
                .filter(|message| message.role == pet_kernel::ports::Role::Tool)
                .map(|message| message.text.clone())
                .collect::<Vec<_>>()
        })
        .collect();

    drop(writer);
    served.abort();
    let _ = served.await;
    RpcScheduleOutcome {
        requests,
        accepted_responses,
        offered,
        tool_results,
        terminal,
    }
}

fn empty_workspace_fixture(
    label: &str,
    turns: Vec<ScriptedTurn>,
) -> (PathBuf, Arc<Harness>, Arc<ScriptedProvider>) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let provider = provider_script(turns);
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = format!("profile:schedule-no-workspace-{label}");
    config.workspace_id = String::new();
    config.workflow = pet_harness::ApprovalPolicy::Allow;
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone()),
    );
    (root, harness, provider)
}

/// Real RPC over a duplex pair and a real harness: with an empty workspace id
/// and a host that accepts `scheduleHost.v1`, the model is offered the schedule
/// tools. The global reminder reaches the host with an empty `workspaceId` and
/// its arguments untouched, and a created receipt completes the tool.
#[tokio::test(flavor = "multi_thread")]
async fn empty_workspace_offers_schedule_and_global_notify_succeeds() {
    let (root, harness, provider) = empty_workspace_fixture(
        "global",
        vec![
            ScriptedTurn::tool_use(vec![schedule_create("notify", "global", GLOBAL_TEXT)]),
            ScriptedTurn::text("done"),
        ],
    );
    let outcome = run_schedule_rpc(
        &harness,
        &provider,
        "submission:schedule-global",
        "10 秒后提醒我喝水",
    )
    .await;
    for required in ["schedule.create", "schedule.list", "schedule.cancel"] {
        assert!(
            outcome.offered.iter().any(|name| name == required),
            "an empty-workspace UI turn with a scheduleHost must be offered {required}: {:?}",
            outcome.offered
        );
    }
    assert_eq!(
        outcome.requests.len(),
        1,
        "the schedule.create call must reach the bound host: {:?}",
        outcome.requests
    );
    let request = &outcome.requests[0];
    assert_eq!(request["verb"], "create", "{request}");
    assert_eq!(
        request["workspaceId"], "",
        "empty workspace identity must be stated, not invented: {request}"
    );
    assert_eq!(request["arguments"]["scope"], "global", "{request}");
    assert_eq!(request["arguments"]["action"], "notify", "{request}");
    assert_eq!(request["arguments"]["text"], GLOBAL_TEXT, "{request}");
    assert!(
        request["receiptToken"]
            .as_str()
            .is_some_and(|token| token.len() == 64),
        "a create request carries its receipt token: {request}"
    );
    assert_eq!(
        outcome.accepted_responses, 1,
        "the host answer was accepted"
    );
    assert!(
        outcome
            .tool_results
            .iter()
            .any(|text| text.contains("\"status\":\"created\"") && text.contains(TASK_ID)),
        "the global reminder must complete as created: {:?}",
        outcome.tool_results
    );
    assert_ne!(
        outcome.terminal["terminalState"], "failed",
        "the turn did not complete cleanly: {}",
        outcome.terminal
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A `scope=workspace` request in the same empty identity is forwarded as the
/// model wrote it and answered with the host's refusal; the engine neither
/// promotes it to global nor turns it into a created reminder.
#[tokio::test(flavor = "multi_thread")]
async fn empty_workspace_workspace_scope_is_forwarded_and_refused() {
    let (root, harness, provider) = empty_workspace_fixture(
        "workspace-scope",
        vec![
            ScriptedTurn::tool_use(vec![schedule_create("notify", "workspace", "工作区提醒")]),
            ScriptedTurn::text("done"),
        ],
    );
    let outcome = run_schedule_rpc(
        &harness,
        &provider,
        "submission:schedule-workspace",
        "10 秒后提醒我喝水",
    )
    .await;
    assert_eq!(outcome.requests.len(), 1, "{:?}", outcome.requests);
    let request = &outcome.requests[0];
    assert_eq!(request["verb"], "create", "{request}");
    assert_eq!(request["workspaceId"], "", "{request}");
    assert_eq!(
        request["arguments"]["scope"], "workspace",
        "the engine must not rewrite a workspace request into a global one: {request}"
    );
    assert_eq!(outcome.accepted_responses, 1);
    assert!(
        outcome
            .tool_results
            .iter()
            .any(|text| text.contains("\"status\":\"denied\"")),
        "the workspace request must return the host's refusal, not success: {:?}",
        outcome.tool_results
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The same empty-workspace RPC path, but the host did not accept
/// `scheduleHost.v1`: the schedule tools must stay out of the model's table.
#[tokio::test(flavor = "multi_thread")]
async fn empty_workspace_without_schedule_host_offers_no_schedule_tools() {
    let root = temp_root("unsupported");
    let workspace = root.join("workspace");
    let provider = provider_script(vec![ScriptedTurn::text("done")]);
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:schedule-no-host".into();
    config.workspace_id = String::new();
    config.workflow = pet_harness::ApprovalPolicy::Allow;
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone()),
    );

    let (mut writer, mut lines, served) = rpc_client(&harness).await;
    send(&mut writer, &hello_frame(json!([]))).await;
    let hello = read_frame(&mut lines).await;
    assert!(
        hello["result"]["featuresAccepted"]
            .as_array()
            .is_some_and(|features| features.is_empty()),
        "this connection has no scheduleHost: {hello}"
    );
    let mut frames = frames_channel(lines).await;

    let identity = harness.instance_identity();
    send(
        &mut writer,
        &json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session.submit",
            "params": {
                "identity": identity.to_value(),
                "submission": {
                    "submissionId": "submission:schedule-no-host",
                    "payload": {
                        "text": "hello",
                        "sourceKind": "ui"
                    }
                }
            }
        }),
    )
    .await;

    let deadline = Instant::now() + Duration::from_secs(15);
    while provider.last_request().is_none() {
        assert!(Instant::now() < deadline, "the model was never asked");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let request = provider.last_request().expect("the model was asked");
    let offered: Vec<&str> = request
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect();
    assert!(
        !offered.iter().any(|name| name.starts_with("schedule.")),
        "without scheduleHost.v1 the schedule tools must not be offered: {offered:?}"
    );

    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        while let Ok(frame) = frames.try_recv() {
            assert!(
                frame["method"] != "scheduleHost.request",
                "no host is bound, so no schedule request may be sent: {frame}"
            );
        }
        if let Some(terminal) = turn_terminal_payload(&harness, &identity) {
            assert_ne!(
                terminal["terminalState"], "failed",
                "the turn did not finish cleanly: {terminal}"
            );
            break;
        }
        assert!(Instant::now() < deadline, "the turn did not finish");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    drop(writer);
    served.abort();
    let _ = served.await;
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Process: real `pet-harness serve --stdio` with no `--workspace-id`
// ---------------------------------------------------------------------------

struct StdioServer {
    child: Child,
    stdin: ChildStdin,
    frames: Receiver<Value>,
    stderr: PathBuf,
}

impl Drop for StdioServer {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl StdioServer {
    fn start(root: &Path, script: &Path) -> StdioServer {
        let profile = format!(
            "profile:schedule-no-workspace-{}",
            root.file_name().unwrap().to_string_lossy()
        );
        let mut child = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
            .arg("serve")
            .arg("--stdio")
            .arg("--root")
            .arg(root.join("store"))
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--profile")
            .arg(&profile)
            .arg("--script")
            .arg(script)
            .arg("--approval")
            .arg("allow")
            .arg("--max-requests")
            .arg("8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(root.join("server.err")).expect("stderr file"),
            ))
            .spawn()
            .expect("spawn pet-harness serve --stdio");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = BufReader::new(child.stdout.take().expect("stdout"));
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || {
            for line in stdout.lines() {
                let Ok(line) = line else { break };
                let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
                    continue;
                };
                if tx.send(value).is_err() {
                    break;
                }
            }
        });
        StdioServer {
            child,
            stdin,
            frames: rx,
            stderr: root.join("server.err"),
        }
    }

    fn send(&mut self, frame: &Value) {
        self.stdin
            .write_all(format!("{frame}\n").as_bytes())
            .expect("write frame");
        self.stdin.flush().expect("flush frame");
    }

    fn next_frame(&mut self) -> Value {
        let stderr = self.stderr.clone();
        self.frames
            .recv_timeout(Duration::from_secs(20))
            .unwrap_or_else(|error| {
                panic!(
                    "no frame arrived ({error}); stderr: {}",
                    std::fs::read_to_string(stderr).unwrap_or_default()
                )
            })
    }
}

/// The real binary, launched without `--workspace-id`: the hello reports an
/// empty `workspaceId`, the host advertises `scheduleHost.v1`, and the model's
/// `schedule.create` global reminder reaches the host and completes the turn.
#[test]
fn process_without_workspace_id_reaches_schedule_host() {
    let root = temp_root("process");
    let script = write_script(
        &root,
        json!([
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [{
                    "name": "schedule.create",
                    "arguments": {
                        "action": "notify",
                        "scope": "global",
                        "text": GLOBAL_TEXT,
                        "title": "喝水提醒",
                        "when": 10
                    }
                }]
            },
            {"text": "done", "finishReason": "stop"}
        ]),
    );
    let mut served = StdioServer::start(&root, &script);

    served.send(&json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "clientKind": "test",
            "clientVersion": "schedule-no-workspace",
            "transport": {"kind": "stdio"},
            "features": [{"name": "scheduleHost.v1", "required": true}]
        }
    }));
    let hello = served.next_frame();
    assert_eq!(hello["id"], 1, "hello answer: {hello}");
    assert_eq!(
        hello["result"]["workspaceId"], "",
        "the process was launched without --workspace-id: {hello}"
    );
    assert!(
        hello["result"]["featuresAccepted"]
            .as_array()
            .is_some_and(|features| features.iter().any(|feature| feature == "scheduleHost.v1")),
        "scheduleHost.v1 must be accepted: {hello}"
    );
    let result = &hello["result"];
    let identity = json!({
        "profileId": result["profileId"],
        "instanceId": result["instanceId"],
        "instanceEpoch": result["instanceEpoch"],
        "backendId": "backend:local-harness",
        "sessionId": "session:schedule-process",
        "branchId": "branch:main"
    });
    served.send(&json!({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session.attach",
        "params": {
            "identity": identity,
            "cursor": {
                "mode": "live_only",
                "instanceId": result["instanceId"],
                "instanceEpoch": result["instanceEpoch"],
                "sequence": 0
            },
            "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false}
        }
    }));
    let attach = served.next_frame();
    assert_eq!(attach["id"], 2, "attach answer: {attach}");
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    served.send(&json!({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "session.submit",
        "params": {
            "identity": identity,
            "submission": {
                "submissionId": "submission:schedule-process",
                "payload": {
                    "text": "10 秒后提醒我喝水",
                    "sourceKind": "ui"
                }
            }
        }
    }));

    let deadline = Instant::now() + Duration::from_secs(30);
    let mut request: Option<Value> = None;
    let mut respond_id = 4u64;
    let mut accepted = false;
    loop {
        assert!(Instant::now() < deadline, "turn did not finish in time");
        let frame = served.next_frame();
        if frame["method"] == "scheduleHost.request" {
            let params = frame["params"].clone();
            if request.is_none() {
                request = Some(params.clone());
            }
            served.send(&json!({
                "jsonrpc": "2.0",
                "id": respond_id,
                "method": "scheduleHost.respond",
                "params": {
                    "identity": params["identity"],
                    "receipt": {
                        "status": "created",
                        "task_id": TASK_ID,
                        "next_at": "2026-12-16T00:00:10Z"
                    }
                }
            }));
            respond_id += 1;
            continue;
        }
        if frame["id"].as_u64().is_some_and(|id| id >= 4) {
            assert!(frame.get("error").is_none(), "respond failed: {frame}");
            assert_eq!(frame["result"]["accepted"], true, "{frame}");
            accepted = true;
            continue;
        }
        if frame["method"] == "event"
            && frame["params"]["class"] == "durable"
            && frame["params"]["envelope"]["category"] == "turn_terminal"
        {
            let terminal = &frame["params"]["envelope"]["payload"];
            assert_ne!(
                terminal["terminalState"], "failed",
                "the turn did not complete cleanly: {terminal}"
            );
            break;
        }
    }
    let request = request.expect("the process must send scheduleHost.request to the host");
    assert_eq!(request["verb"], "create", "{request}");
    assert_eq!(request["workspaceId"], "", "{request}");
    assert_eq!(request["arguments"]["scope"], "global", "{request}");
    assert_eq!(request["arguments"]["text"], GLOBAL_TEXT, "{request}");
    assert!(accepted, "the host's created receipt was accepted");

    let _ = std::fs::remove_dir_all(&root);
}
