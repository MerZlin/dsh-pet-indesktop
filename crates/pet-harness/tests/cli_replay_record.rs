//! The CLI entry for provider record/replay: `--provider replay --fixture` and `--record`.
//!
//! What this file proves, in the order the flags are used:
//!
//! 1. `run --record <path>` records a real adapter turn over a loopback socket (the same
//!    OpenAI SSE adapter a hosted endpoint would use), then the socket is gone.
//! 2. `run --provider replay --fixture <path>` replays that recording with `--base-url`
//!    pointed at an unreachable address: the turn completes, and no socket is opened.
//! 3. The record and two replays agree on the terminal state, the reason codes, the
//!    answer, the model call count and the usage rows.
//! 4. The three committed fixtures (normal, 429-then-success, empty response) replay
//!    twice through the same entry with the same audit.
//! 5. A tool round trip — a request that asks for a tool and the request that answers with
//!    its result — is recorded as one version-3 fixture (two ordered requests) and
//!    replayed twice; the same fixture with its requests swapped is refused.
//! 6. The CLI's error paths: a missing fixture file, a malformed fixture, a request the
//!    fixture did not record (`fixture_miss`, non-zero), a missing `--fixture`, and a
//!    `--fixture` on a non-replay provider.
//!
//! The loopback endpoint is reached only by the *record* run. The replay run's base URL is
//! `http://127.0.0.1:1/v1`, so a network fallback would fail instead of silently passing.

use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::Value;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-cli-replay-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn run_harness(root: &Path, workspace: &Path, extra: &[&str]) -> Output {
    run_harness_env(root, workspace, extra, &[])
}

fn run_harness_env(root: &Path, workspace: &Path, extra: &[&str], env: &[(&str, &str)]) -> Output {
    let mut command = Command::new(binary());
    command
        .arg("run")
        .arg("--root")
        .arg(root)
        .arg("--workspace")
        .arg(workspace);
    for argument in extra {
        command.arg(argument);
    }
    for (name, value) in env {
        command.env(name, value);
    }
    command.output().expect("run pet-harness")
}

fn summary(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout).unwrap_or_else(|error| {
        panic!(
            "the run printed no JSON summary ({error}); stderr: {}",
            String::from_utf8_lossy(&output.stderr)
        )
    })
}

fn stderr(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).to_string()
}

/// One SSE answer: one text delta, a stop, a usage report and the terminator.
fn answer_stream() -> String {
    concat!(
        "data: {\"id\":\"chatcmpl-cli\",\"object\":\"chat.completion.chunk\",",
        "\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"wire hello\"}}]}\n\n",
        "data: {\"id\":\"chatcmpl-cli\",\"object\":\"chat.completion.chunk\",",
        "\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
        "data: {\"id\":\"chatcmpl-cli\",\"object\":\"chat.completion.chunk\",\"choices\":[],",
        "\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":3,\"total_tokens\":15}}\n\n",
        "data: [DONE]\n\n"
    )
    .to_string()
}

/// A one-shot loopback endpoint that answers one POST and counts connections.
struct Endpoint {
    base_url: String,
    connections: Arc<AtomicUsize>,
}

impl Endpoint {
    fn start(answer: String) -> Endpoint {
        Endpoint::start_answers(vec![answer])
    }

    /// Serves one answer per accepted connection, in order.
    ///
    /// A tool round trip is two requests, so the record run opens two sockets; each gets
    /// the next scripted answer. The listener stops after the last answer, so a replay
    /// that reached the network would find nothing to talk to even if it got past the
    /// connection counter.
    fn start_answers(answers: Vec<String>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        listener
            .set_nonblocking(true)
            .expect("nonblocking listener");
        let address = listener.local_addr().expect("address");
        let connections = Arc::new(AtomicUsize::new(0));
        let opened = Arc::clone(&connections);
        std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(30);
            let mut answers = answers.into_iter().peekable();
            loop {
                if Instant::now() > deadline {
                    return;
                }
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        opened.fetch_add(1, Ordering::SeqCst);
                        let Some(answer) = answers.next() else {
                            let _ = stream.shutdown(std::net::Shutdown::Both);
                            return;
                        };
                        // `accept` inherits the listener's non-blocking mode on Windows (std
                        // does not reset it), so the first read would return `WouldBlock`
                        // whenever the client's bytes had not landed yet. The connection is
                        // live at that point; block on it instead of mistaking it for a
                        // dead peer.
                        stream
                            .set_nonblocking(false)
                            .expect("blocking connection socket");
                        stream.set_read_timeout(Some(Duration::from_secs(10))).ok();
                        let mut request = Vec::new();
                        let mut chunk = [0u8; 4096];
                        // Read the head, then exactly Content-Length bytes of body.
                        let head_end = loop {
                            match stream.read(&mut chunk) {
                                Ok(0) | Err(_) => return,
                                Ok(read) => request.extend_from_slice(&chunk[..read]),
                            }
                            if let Some(at) = find(&request, b"\r\n\r\n") {
                                break at + 4;
                            }
                        };
                        let head = String::from_utf8_lossy(&request[..head_end]).to_lowercase();
                        let declared: usize = head
                            .lines()
                            .find_map(|line| line.strip_prefix("content-length:"))
                            .and_then(|value| value.trim().parse().ok())
                            .unwrap_or(0);
                        while request.len() < head_end + declared {
                            match stream.read(&mut chunk) {
                                Ok(0) | Err(_) => break,
                                Ok(read) => request.extend_from_slice(&chunk[..read]),
                            }
                        }
                        let reply = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{answer}",
                            answer.len()
                        );
                        let _ = stream.write_all(reply.as_bytes());
                        let _ = stream.flush();
                        if answers.peek().is_none() {
                            return;
                        }
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => return,
                }
            }
        });
        Endpoint {
            base_url: format!("http://{address}/v1"),
            connections,
        }
    }

    fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn fixtures_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-providers/tests/fixtures/replay")
}

fn assert_replay_summary(label: &str, output: &Output, terminal: &str, reason: &str) {
    let report = summary(output);
    assert_eq!(
        report["terminalState"],
        terminal,
        "{label}: stdout={} stderr={}",
        report,
        stderr(output)
    );
    assert_eq!(
        report["reasonCodes"][0]["code"], reason,
        "{label}: {}",
        report["reasonCodes"]
    );
}

#[test]
fn a_recorded_turn_replays_with_an_unreachable_base_url_and_the_same_numbers() {
    let root = temp_root("roundtrip");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    let fixture = root.join("recorded.json");
    std::fs::write(&task, r#"{"text":"Say hello from the wire"}"#).expect("task file");

    // ---- record: the real OpenAI SSE adapter, one loopback socket. ----------------
    let endpoint = Endpoint::start(answer_stream());
    let record = run_harness_env(
        &root.join("store-record"),
        &workspace,
        &[
            "--provider",
            "openai",
            "--model",
            "wire-model",
            "--base-url",
            &endpoint.base_url,
            "--api-key-env",
            "PET_CLI_REPLAY_TEST_KEY",
            "--context-window",
            "131072",
            "--max-output-tokens",
            "8192",
            "--record",
            fixture.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
        &[("PET_CLI_REPLAY_TEST_KEY", "sk-cli-replay-not-a-real-key")],
    );
    assert_eq!(
        record.status.code(),
        Some(5),
        "an unverified one-shot records and exits 5: {}",
        stderr(&record)
    );
    assert!(
        stderr(&record).contains("recorded 1 attempt(s)"),
        "the recording is announced: {}",
        stderr(&record)
    );
    assert!(fixture.is_file(), "the fixture was written");
    assert_eq!(endpoint.connections(), 1, "one live socket for the record");

    let recorded = summary(&record);
    assert_eq!(recorded["answer"], "wire hello");
    assert_eq!(recorded["tokensMeasured"], 15);

    // ---- replay twice: the endpoint is gone; the base URL cannot answer. ----------
    let mut replays = Vec::new();
    for label in ["replay-1", "replay-2"] {
        let replay = run_harness(
            &root.join(format!("store-{label}")),
            &workspace,
            &[
                "--provider",
                "replay",
                "--fixture",
                fixture.to_str().expect("fixture path"),
                "--base-url",
                "http://127.0.0.1:1/v1",
                "--task",
                task.to_str().expect("task path"),
            ],
        );
        assert_eq!(
            replay.status.code(),
            Some(5),
            "{label}: the replay completes the same turn: {}",
            stderr(&replay)
        );
        let replayed = summary(&replay);
        assert_same_audit(label, &recorded, &replayed, 1);
        // The measurement is the recorded measurement. The row also carries this
        // invocation's own ids and timestamps, which are launch facts and are not part of
        // the replay claim.
        assert_eq!(
            replayed["requestUsage"][0]["usage"], recorded["requestUsage"][0]["usage"],
            "{label}: the replayed usage is the recorded measurement"
        );
        assert_eq!(
            replayed["requestUsage"][0]["attempt"], recorded["requestUsage"][0]["attempt"],
            "{label}: the replayed attempt count is the recorded one"
        );
        replays.push(replayed);
    }
    assert_same_audit("replay-2 vs replay-1", &replays[0], &replays[1], 1);
    // The record endpoint accepted exactly one connection, and the replay could not
    // reach anything: its base URL is port 1 on loopback.
    assert_eq!(
        endpoint.connections(),
        1,
        "the replay opened no socket at all"
    );
}

#[test]
fn the_three_committed_fixtures_replay_twice_through_the_cli() {
    let root = temp_root("fixtures");
    let workspace = root.join("workspace");
    let task = fixtures_dir().join("task.json");
    for (fixture, terminal, reason) in [
        (
            "normal.json",
            "delivered_unverified",
            "delivered_without_criteria",
        ),
        (
            "rate-limit-then-success.json",
            "delivered_unverified",
            "delivered_without_criteria",
        ),
        ("empty-response.json", "failed", "empty_response"),
    ] {
        let path = fixtures_dir().join(fixture);
        // The committed fixtures stay in the legacy v2 `requestMatch` digest format:
        // updating a digest for a changed prompt/tool baseline must not silently convert
        // their format or strip their recorded fields.
        let committed_shape: Value = serde_json::from_str(
            &std::fs::read_to_string(&path).expect("committed fixture readable"),
        )
        .expect("committed fixture JSON");
        assert_eq!(
            committed_shape["formatVersion"],
            serde_json::json!(2),
            "{fixture}: legacy v2 fixture format preserved"
        );
        assert_eq!(
            committed_shape["exchanges"],
            serde_json::json!([]),
            "{fixture}: v2 fixtures match by canonicalDigest, not wire exchanges"
        );
        assert_eq!(
            committed_shape["normalizations"],
            serde_json::json!([]),
            "{fixture}: no normalization sites, so estimatedInputTokens is exact across runs"
        );
        let mut reports = Vec::new();
        for run in ["run-1", "run-2"] {
            let output = run_harness(
                &root.join(format!("store-{run}-{fixture}")),
                &workspace,
                &[
                    "--provider",
                    "replay",
                    "--fixture",
                    path.to_str().expect("fixture path"),
                    "--base-url",
                    "http://127.0.0.1:1/v1",
                    "--task",
                    task.to_str().expect("task path"),
                ],
            );
            assert_replay_summary(fixture, &output, terminal, reason);
            let report = summary(&output);
            assert_eq!(
                output.status.code().map(i64::from),
                report["exitCode"].as_i64(),
                "{fixture} {run}: process exit code matches summary exitCode"
            );
            reports.push(report);
        }
        let requests = reports[0]["requestUsage"]
            .as_array()
            .map(Vec::len)
            .unwrap_or_default();
        assert_same_audit(fixture, &reports[0], &reports[1], requests);
        // Two CLI invocations must assemble and size the canonical prompt identically,
        // not merely land on the same terminal label.
        let usage0 = reports[0]["requestUsage"].as_array().expect("usage rows 0");
        let usage1 = reports[1]["requestUsage"].as_array().expect("usage rows 1");
        assert_eq!(
            usage0.len(),
            usage1.len(),
            "same booked row count across replays"
        );
        for (left_row, right_row) in usage0.iter().zip(usage1.iter()) {
            for field in [
                "estimatedInputTokens",
                "systemPromptTokens",
                "toolSchemaTokens",
            ] {
                assert_eq!(
                    right_row["contextComposition"][field], left_row["contextComposition"][field],
                    "{fixture}: second CLI replay sized {field} differently"
                );
            }
        }
        if fixture == "rate-limit-then-success.json" {
            for report in &reports {
                assert_eq!(
                    report["modelCalls"], 2,
                    "the recorded 429 and its retry are both booked"
                );
                assert_eq!(
                    report["requestUsage"][0]["attempt"], 2,
                    "the retry is the second HTTP attempt"
                );
                assert_eq!(report["answer"], "replay fixture ok");
            }
        }
    }
}

/// One SSE stream from a list of JSON events, terminated the way an endpoint ends one.
fn sse(events: Vec<Value>) -> String {
    let mut out = String::new();
    for event in events {
        out.push_str("data: ");
        out.push_str(&serde_json::to_string(&event).expect("event serializes"));
        out.push_str("\n\n");
    }
    out.push_str("data: [DONE]\n\n");
    out
}

/// The tool call the model makes on its first request: write the report, then stop.
///
/// The argument string arrives in two deltas, which is how a real endpoint streams it:
/// the adapter has to join them before the call can be dispatched.
fn tool_call_stream(path: &str) -> String {
    let arguments = serde_json::json!({"path": path, "content": "the fixture body"}).to_string();
    let cut = arguments
        .char_indices()
        .nth(arguments.chars().count() / 2)
        .map(|(index, _)| index)
        .unwrap_or(0);
    let (head, tail) = arguments.split_at(cut);
    sse(vec![
        serde_json::json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0, "id": "call_1", "type": "function",
                    "function": {"name": "fs_write", "arguments": head}
                }]
            }}]
        }),
        serde_json::json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {
                "tool_calls": [{"index": 0, "function": {"arguments": tail}}]
            }}]
        }),
        serde_json::json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
        }),
        serde_json::json!({
            "id": "chatcmpl-call",
            "choices": [],
            "usage": {"prompt_tokens": 210, "completion_tokens": 31, "total_tokens": 241}
        }),
    ])
}

/// The answer the model gives once the tool result is in.
fn answer_after_tool_stream() -> String {
    sse(vec![
        serde_json::json!({
            "id": "chatcmpl-answer",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "content": "the report is written"
            }}]
        }),
        serde_json::json!({
            "id": "chatcmpl-answer",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
        }),
        serde_json::json!({
            "id": "chatcmpl-answer",
            "choices": [],
            "usage": {"prompt_tokens": 268, "completion_tokens": 24, "total_tokens": 292}
        }),
    ])
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// Puts the workspace back to what the recording turn found: no report file.
fn clear_workspace(root: &Path) {
    let workspace = root.join("workspace");
    let _ = std::fs::remove_dir_all(&workspace);
    std::fs::create_dir_all(&workspace).expect("workspace");
}

/// The audit fields two runs of one fixture have to agree on.
const AUDIT_KEYS: [&str; 12] = [
    "terminalState",
    "reasonCodes",
    "answer",
    "modelCalls",
    "toolExecutions",
    "eventsWritten",
    "rounds",
    "tokensMeasured",
    "tokensEstimated",
    "tokensReserved",
    "usageComplete",
    "exitCode",
];

fn assert_same_audit(label: &str, left: &Value, right: &Value, requests: usize) {
    for key in AUDIT_KEYS {
        assert_eq!(
            right[key], left[key],
            "{label}: the two runs disagree on {key}: left={} right={}",
            left[key], right[key]
        );
    }
    for index in 0..requests {
        assert_eq!(
            right["requestUsage"][index]["usage"], left["requestUsage"][index]["usage"],
            "{label}: request {index} booked a different usage"
        );
        assert_eq!(
            right["requestUsage"][index]["attempt"], left["requestUsage"][index]["attempt"],
            "{label}: request {index} booked a different attempt count"
        );
    }
}

/// The CLI gap this test closes: one recorded turn, two requests, replayed twice.
///
/// The first request asks for a tool call, the harness writes the file, and the second
/// request carries the assistant message and the tool result. Both must come out of one
/// fixture in order, and request 2's answer must never be served for request 1.
#[test]
fn a_tool_round_trip_records_two_requests_and_replays_twice() {
    let root = temp_root("tool-roundtrip");
    let workspace = root.join("workspace");
    let report_path = workspace.join("report.txt");
    let task = root.join("task.json");
    let fixture = root.join("fixture.json");
    std::fs::write(&task, r#"{"text":"把结论写进 workspace/report.txt"}"#).expect("task file");

    // ---- record: two real requests over two loopback sockets. ----------------------
    let endpoint = Endpoint::start_answers(vec![
        tool_call_stream(&display(&report_path)),
        answer_after_tool_stream(),
    ]);
    let record = run_harness_env(
        &root.join("store-record"),
        &workspace,
        &[
            "--provider",
            "openai",
            "--model",
            "wire-model",
            "--base-url",
            &endpoint.base_url,
            "--api-key-env",
            "PET_CLI_REPLAY_TEST_KEY",
            "--context-window",
            "131072",
            "--max-output-tokens",
            "8192",
            "--approval",
            "allow",
            "--exec-tier",
            "workspace",
            "--record",
            fixture.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
        &[("PET_CLI_REPLAY_TEST_KEY", "sk-cli-replay-not-a-real-key")],
    );
    assert_eq!(
        record.status.code(),
        Some(5),
        "an unverified one-shot records and exits 5: {}",
        stderr(&record)
    );
    assert!(
        stderr(&record).contains("recorded 2 attempt(s) over 2 request(s)"),
        "the recording counts both requests: {}",
        stderr(&record)
    );
    assert_eq!(endpoint.connections(), 2, "one live socket per request");
    assert_eq!(
        std::fs::read_to_string(&report_path).expect("the recorded tool ran"),
        "the fixture body"
    );

    let recorded = summary(&record);
    assert_eq!(
        recorded["modelCalls"], 2,
        "the tool round is two model calls"
    );
    assert_eq!(recorded["toolExecutions"], 1);
    assert_eq!(
        recorded["requestUsage"].as_array().map(Vec::len),
        Some(2),
        "both requests are booked: {}",
        recorded["requestUsage"]
    );

    // ---- the fixture states two requests, in order, and why the ids are normalized.
    let shape: Value =
        serde_json::from_str(&std::fs::read_to_string(&fixture).expect("the fixture was written"))
            .expect("the fixture is JSON");
    assert_eq!(
        shape["formatVersion"], 3,
        "two requests is the version 3 shape"
    );
    assert!(
        shape.get("requestMatch").is_none(),
        "the digests live in requests[]: {shape}"
    );
    assert_eq!(shape["requests"].as_array().map(Vec::len), Some(2));
    assert_eq!(
        shape["requests"][0]["attempts"].as_array().map(Vec::len),
        Some(1)
    );
    assert_eq!(
        shape["requests"][1]["attempts"].as_array().map(Vec::len),
        Some(1)
    );
    assert_ne!(
        shape["requests"][0]["requestMatch"]["canonicalDigest"],
        shape["requests"][1]["requestMatch"]["canonicalDigest"],
        "the two requests carry two digests"
    );
    let pointers: Vec<&str> = shape["normalizations"]
        .as_array()
        .expect("normalizations")
        .iter()
        .filter_map(|site| site["pointer"].as_str())
        .collect();
    assert!(
        pointers
            .iter()
            .any(|pointer| pointer.ends_with("/toolCallId"))
            && pointers
                .iter()
                .any(|pointer| pointer.ends_with("/toolCalls/0/id")),
        "the loop-minted operation ids are the declared positions: {pointers:?}"
    );

    // ---- replay twice, with the endpoint gone and the workspace reset. ------------
    let mut replays = Vec::new();
    for label in ["replay-1", "replay-2"] {
        clear_workspace(&root);
        let output = run_harness(
            &root.join(format!("store-{label}")),
            &workspace,
            &[
                "--provider",
                "replay",
                "--fixture",
                fixture.to_str().expect("fixture path"),
                "--base-url",
                "http://127.0.0.1:1/v1",
                "--approval",
                "allow",
                "--exec-tier",
                "workspace",
                "--task",
                task.to_str().expect("task path"),
            ],
        );
        assert_eq!(
            output.status.code(),
            Some(5),
            "{label}: {}",
            stderr(&output)
        );
        let report = summary(&output);
        assert_same_audit(label, &recorded, &report, 2);
        assert_eq!(
            std::fs::read_to_string(&report_path).expect("the replayed tool ran"),
            "the fixture body",
            "{label}: the recorded tool call was dispatched again"
        );
        replays.push(report);
    }
    assert_same_audit("replay-2 vs replay-1", &replays[0], &replays[1], 2);
    assert_eq!(endpoint.connections(), 2, "no replay opened a socket");

    // ---- negative: the same fixture with its two requests swapped. ----------------
    //
    // The turn's first request now matches recorded request 2. Serving it would hand the
    // turn the answer to a question it has not asked yet, so the replay refuses.
    let mut swapped = shape.clone();
    swapped["requests"]
        .as_array_mut()
        .expect("requests")
        .swap(0, 1);
    let swapped_path = root.join("swapped.json");
    std::fs::write(
        &swapped_path,
        serde_json::to_string_pretty(&swapped).expect("json"),
    )
    .expect("swapped fixture");
    clear_workspace(&root);
    let out_of_order = run_harness(
        &root.join("store-swapped"),
        &workspace,
        &[
            "--provider",
            "replay",
            "--fixture",
            swapped_path.to_str().expect("fixture path"),
            "--base-url",
            "http://127.0.0.1:1/v1",
            "--approval",
            "allow",
            "--exec-tier",
            "workspace",
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(
        out_of_order.status.code(),
        Some(1),
        "a reordered fixture is refused: {}",
        stderr(&out_of_order)
    );
    let report = summary(&out_of_order);
    assert_eq!(report["terminalState"], "failed");
    let detail = report["reasonCodes"][0]["detail"]
        .as_str()
        .unwrap_or_default();
    assert!(
        detail.contains("fixture_miss:")
            && detail.contains("recorded request 2 (1-based)")
            && detail.contains("request 1 is next"),
        "the refusal names the order: {detail}"
    );
    assert_eq!(
        endpoint.connections(),
        2,
        "the refusal opened no socket, so the miss was answered from the fixture"
    );
}

#[test]
fn a_missing_fixture_file_is_refused_before_the_store_opens() {
    let root = temp_root("missing");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    std::fs::write(&task, r#"{"text":"hello"}"#).expect("task file");
    let missing = root.join("does-not-exist.json");
    let output = run_harness(
        &root.join("store"),
        &workspace,
        &[
            "--provider",
            "replay",
            "--fixture",
            missing.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(output.status.code(), Some(2), "{}", stderr(&output));
    assert!(
        stderr(&output).contains("--fixture") && stderr(&output).contains("does-not-exist.json"),
        "the refusal names the file: {}",
        stderr(&output)
    );
}

#[test]
fn a_malformed_fixture_is_refused_with_the_parse_error() {
    let root = temp_root("malformed");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    let fixture = root.join("bad.json");
    std::fs::write(&task, r#"{"text":"hello"}"#).expect("task file");
    std::fs::write(&fixture, "{ not json").expect("bad fixture");
    let output = run_harness(
        &root.join("store"),
        &workspace,
        &[
            "--provider",
            "replay",
            "--fixture",
            fixture.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(output.status.code(), Some(2), "{}", stderr(&output));
    assert!(
        stderr(&output).contains("malformed replay fixture JSON"),
        "{}",
        stderr(&output)
    );
}

#[test]
fn an_unrecorded_request_is_a_typed_miss_with_a_nonzero_exit() {
    let root = temp_root("miss");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    let fixture = fixtures_dir().join("normal.json");
    std::fs::write(&task, r#"{"text":"This request was never recorded"}"#).expect("task file");
    let output = run_harness(
        &root.join("store"),
        &workspace,
        &[
            "--provider",
            "replay",
            "--fixture",
            fixture.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(output.status.code(), Some(1), "{}", stderr(&output));
    let report = summary(&output);
    assert_eq!(report["terminalState"], "failed");
    let detail = report["reasonCodes"][0]["detail"]
        .as_str()
        .unwrap_or_default();
    assert!(
        detail.contains("fixture_miss:"),
        "the refusal is typed: {detail}"
    );
}

#[test]
fn replay_without_fixture_and_fixture_without_replay_are_both_refused() {
    let root = temp_root("parse");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    std::fs::write(&task, r#"{"text":"hello"}"#).expect("task file");

    let no_fixture = run_harness(
        &root.join("store-a"),
        &workspace,
        &[
            "--provider",
            "replay",
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(no_fixture.status.code(), Some(2));
    assert!(
        stderr(&no_fixture).contains("--provider replay needs --fixture"),
        "{}",
        stderr(&no_fixture)
    );

    let stray_fixture = run_harness(
        &root.join("store-b"),
        &workspace,
        &[
            "--provider",
            "openai",
            "--model",
            "m",
            "--fixture",
            fixture_path_str(),
            "--task",
            task.to_str().expect("task path"),
        ],
    );
    assert_eq!(stray_fixture.status.code(), Some(2));
    assert!(
        stderr(&stray_fixture).contains("--fixture belongs to `--provider replay`"),
        "{}",
        stderr(&stray_fixture)
    );
}

fn fixture_path_str() -> &'static str {
    // A path is not read before the refusal, so any stable string is enough here.
    "fixtures/replay/normal.json"
}

fn refused_write_stream() -> String {
    let arguments = serde_json::json!({
        "content": "SECRET_REFUSED_BODY_9911_MUST_NOT_TRAVEL"
    })
    .to_string();
    sse(vec![
        serde_json::json!({
            "id": "chatcmpl-refused",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0, "id": "call_refused_1", "type": "function",
                    "function": {"name": "fs_write", "arguments": arguments}
                }]
            }}]
        }),
        serde_json::json!({
            "id": "chatcmpl-refused",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
        }),
        serde_json::json!({
            "id": "chatcmpl-refused",
            "choices": [],
            "usage": {"prompt_tokens": 210, "completion_tokens": 31, "total_tokens": 241}
        }),
    ])
}

fn refusal_ack_stream() -> String {
    sse(vec![
        serde_json::json!({
            "id": "chatcmpl-ack",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "content": "saw the refusal and corrected course"
            }}]
        }),
        serde_json::json!({
            "id": "chatcmpl-ack",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
        }),
        serde_json::json!({
            "id": "chatcmpl-ack",
            "choices": [],
            "usage": {"prompt_tokens": 268, "completion_tokens": 24, "total_tokens": 292}
        }),
    ])
}

/// A pre-execution refusal is durable and pairs into request 2's history; recording and
/// two CLI replays must carry that exact closed pair (with `{}` arguments, no raw secret)
/// and agree on both request compositions and the terminal audit.
#[test]
fn refused_call_pair_records_and_replays_twice_identically() {
    let root = temp_root("refusal-replay");
    let workspace = root.join("workspace");
    let task = root.join("task.json");
    let fixture = root.join("refused-fixture.json");
    std::fs::write(&task, r#"{"text":"write then handle refusal"}"#).expect("task file");

    let endpoint = Endpoint::start_answers(vec![refused_write_stream(), refusal_ack_stream()]);
    let record = run_harness_env(
        &root.join("store-record"),
        &workspace,
        &[
            "--provider",
            "openai",
            "--model",
            "wire-model",
            "--base-url",
            &endpoint.base_url,
            "--api-key-env",
            "PET_CLI_REPLAY_TEST_KEY",
            "--context-window",
            "131072",
            "--max-output-tokens",
            "8192",
            "--approval",
            "allow",
            "--exec-tier",
            "workspace",
            "--record",
            fixture.to_str().expect("fixture path"),
            "--task",
            task.to_str().expect("task path"),
        ],
        &[("PET_CLI_REPLAY_TEST_KEY", "sk-cli-replay-not-a-real-key")],
    );
    let recorded = summary(&record);
    assert_eq!(
        recorded["terminalState"],
        "delivered_unverified",
        "invalid-argument pre-start refusal settles as fifth state: {recorded} {}",
        stderr(&record)
    );
    assert_eq!(
        record.status.code().map(i64::from),
        recorded["exitCode"].as_i64()
    );
    assert_eq!(endpoint.connections(), 2, "two model calls over loopback");
    assert!(
        !workspace.join("refused.txt").exists(),
        "refused write never touched parent workspace"
    );

    let shape: Value =
        serde_json::from_str(&std::fs::read_to_string(&fixture).expect("recorded fixture exists"))
            .expect("recorded fixture JSON");
    let requests = shape["requests"].as_array().expect("v3 requests array");
    assert_eq!(requests.len(), 2, "two ordered requests recorded: {shape}");
    let digest1 = requests[0]["requestMatch"]["canonicalDigest"]
        .as_str()
        .unwrap_or("")
        .to_string();
    let digest2 = requests[1]["requestMatch"]["canonicalDigest"]
        .as_str()
        .unwrap_or("")
        .to_string();
    assert!(
        digest1.starts_with("sha256:") && digest2.starts_with("sha256:") && digest1 != digest2,
        "round 2 carries refusal context and so has its own canonical request digest: {digest1} vs {digest2}"
    );
    assert_eq!(recorded["modelCalls"], 2);
    assert_eq!(recorded["answer"], "saw the refusal and corrected course");

    let mut replays = Vec::new();
    for label in ["replay-1", "replay-2"] {
        let output = run_harness(
            &root.join(format!("store-{label}")),
            &workspace,
            &[
                "--provider",
                "replay",
                "--fixture",
                fixture.to_str().expect("fixture path"),
                "--base-url",
                "http://127.0.0.1:1/v1",
                "--approval",
                "allow",
                "--exec-tier",
                "workspace",
                "--task",
                task.to_str().expect("task path"),
            ],
        );
        let report = summary(&output);
        assert_eq!(
            output.status.code().map(i64::from),
            recorded["exitCode"].as_i64(),
            "{label} exit code matches record: {}",
            stderr(&output)
        );
        assert_eq!(
            report["terminalState"], "delivered_unverified",
            "{label}: {report}"
        );
        assert_same_audit(label, &recorded, &report, 2);
        replays.push(report);
    }
    assert_same_audit("replay-2 vs replay-1", &replays[0], &replays[1], 2);
    // Canonical request identity is exact (both replays matched the fixture's digests),
    // and the fixture's declared normalization sites must ONLY be per-process tool ids.
    // `contextComposition.estimatedInputTokens` however estimates the raw prompt strings
    // actually sent, whose `tool_call_id` embeds per-process launch time/PID length. So
    // pin every non-tail component and the split identity exactly, and bound the only
    // remaining `dynamicTailTokens` delta by the estimator's envelope constant — never a
    // blind tolerance on the whole prompt estimate.
    let norm_sites = shape["normalizations"]
        .as_array()
        .expect("normalizations array");
    assert!(
        !norm_sites.is_empty()
            && norm_sites.iter().all(|site| {
                let ptr = site["pointer"].as_str().unwrap_or("");
                ptr.ends_with("toolCallId") || ptr.ends_with("/id")
            }),
        "fixture normalizations must cover per-process tool ids only: {norm_sites:#?}"
    );
    let rows0 = replays[0]["requestUsage"].as_array().expect("usage rows 0");
    let rows1 = replays[1]["requestUsage"].as_array().expect("usage rows 1");
    assert_eq!(rows0.len(), rows1.len(), "same booked row count");
    for (index, (left_row, right_row)) in rows0.iter().zip(rows1.iter()).enumerate() {
        let c0 = &left_row["contextComposition"];
        let c1 = &right_row["contextComposition"];
        for field in [
            "systemPromptTokens",
            "toolSchemaTokens",
            "protocolOverheadTokens",
            "prefixTokens",
            "extraTokens",
            "reservedOutputTokens",
        ] {
            assert_eq!(
                c0[field], c1[field],
                "request {index} non-tail component {field} must be identical across replays: c0={c0} c1={c1}"
            );
        }
        assert_eq!(c0["toolSchemaBasis"], c1["toolSchemaBasis"]);
        for comp in [c0, c1] {
            let u = |key: &str| comp[key].as_u64().expect("token count field");
            assert_eq!(
                u("estimatedInputTokens"),
                u("systemPromptTokens")
                    + u("toolSchemaTokens")
                    + u("protocolOverheadTokens")
                    + u("prefixTokens")
                    + u("dynamicTailTokens")
                    + u("extraTokens"),
                "composition parts add up exactly in each replay: {comp}"
            );
        }
        let est0 = c0["estimatedInputTokens"].as_u64().unwrap_or(0);
        let est1 = c1["estimatedInputTokens"].as_u64().unwrap_or(0);
        let tail0 = c0["dynamicTailTokens"].as_u64().unwrap_or(0);
        let tail1 = c1["dynamicTailTokens"].as_u64().unwrap_or(0);
        assert_eq!(
            est0.abs_diff(est1),
            tail0.abs_diff(tail1),
            "estimatedInputTokens delta must come solely from dynamicTailTokens: {c0} vs {c1}"
        );
        assert!(
            est0.abs_diff(est1) < pet_kernel::token_estimate::MESSAGE_ENVELOPE_TOKENS,
            "operation-id length rounding delta {} must stay below one envelope constant ({}): c0={c0} c1={c1}",
            est0.abs_diff(est1),
            pet_kernel::token_estimate::MESSAGE_ENVELOPE_TOKENS
        );
    }
    assert_eq!(
        endpoint.connections(),
        2,
        "replays never opened a new network socket"
    );
}
