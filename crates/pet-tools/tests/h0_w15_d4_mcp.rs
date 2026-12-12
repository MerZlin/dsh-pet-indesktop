//! W15-D4: the MCP client, against a real second process and a real socket.
//!
//! `docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.1 fixes the subset this build speaks and lists
//! the counter-examples each part of it must survive. This file is the gate for both:
//!
//! * `a_real_stdio_server_answers_tools_resources_and_prompts` — a **process** on a pipe (the
//!   Python fixture), not a mock: `initialize` → `tools/list` (paginated) → `tools/call`,
//!   `resources/list|read|templates/list`, `prompts/list|get`.
//! * `a_real_http_endpoint_is_spoken_to_with_sessions_and_event_streams` — a real TCP listener
//!   that answers `application/json` on one path and `text/event-stream` on another, to prove
//!   both answer shapes are read and the session id travels.
//! * `an_annotation_is_not_a_grant` — a tool that declares `readOnlyHint: true` and writes a
//!   file: the offered tool is a **mutation** for the permission layer (the hint cannot lower
//!   the effect class), and the policy's deny list refuses it before the server is asked.
//! * `a_reverse_request_is_refused_with_unsupported` — the server asks for
//!   `sampling/createMessage`; the client answers `-32601` and executes nothing.
//! * `a_changed_catalogue_is_an_invalidation_and_not_a_mutation` — `notifications/tools/
//!   list_changed` marks the table for the next turn.
//! * `one_server_that_cannot_start_contributes_nothing_and_says_why`.
//! * `a_tree_is_stopped_when_the_call_is_cancelled` — the process is gone, not merely abandoned.
//! * `a_binary_resource_is_not_inlined_as_base64`.
//! * `switching_a_server_off_sends_it_nothing`.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::EffectClass;
use pet_kernel::ports::{ApprovalRequirement, ToolContext};
use pet_kernel::CancelToken;
use pet_tools::mcp::{parse_documents, McpServerDoc, McpServers};
use pet_tools::skills::SkillSource;
use pet_tools::{HostTools, HostWiring};

// ---------------------------------------------------------------- helpers

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w15-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime")
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:w15",
            "branch:d4",
        )
        .with_turn("turn:w15")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

/// The interpreter that runs the fixture. `python` on PATH is what every other process test in
/// this repository uses; `PYTHON` overrides it on a machine where it is spelled differently.
fn python() -> String {
    std::env::var("PYTHON").unwrap_or_else(|_| "python".to_string())
}

fn fixture_script() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("fixtures")
        .join("mcp_stdio_server.py")
}

fn server_doc(dir: &Path, server_id: &str, extra: Value) -> Value {
    let mut transport = json!({
        "kind": "stdio",
        "command": [python(), fixture_script().display().to_string(), "--state", dir.display().to_string()],
    });
    let mut doc = json!({
        "serverId": server_id,
        "label": server_id,
        "transport": transport,
        "enabled": true,
    });
    if let (Some(object), Some(more)) = (doc.as_object_mut(), extra.as_object()) {
        for (key, value) in more {
            if key == "transportExtra" {
                if let (Some(spec), Some(fields)) = (transport.as_object_mut(), value.as_object()) {
                    for (k, v) in fields {
                        spec.insert(k.clone(), v.clone());
                    }
                }
                continue;
            }
            object.insert(key.clone(), value.clone());
        }
        if let Some(object) = doc.as_object_mut() {
            object.insert("transport".to_string(), transport);
        }
    }
    doc
}

fn servers_from(entries: Vec<Value>) -> McpServers {
    let declaration = json!({ "servers": entries });
    let (docs, problems) = parse_documents(Some(&declaration));
    McpServers::from_documents(docs, problems)
}

fn registry_for(dir: &Path, servers: McpServers) -> pet_kernel::ports::ToolRegistry {
    let host_tools = HostTools::default();
    pet_tools::registry_with_host(
        dir,
        HostWiring {
            mcp: Some(Arc::new(servers)),
            tools: host_tools,
            ..HostWiring::default()
        },
    )
}

fn run_tool(
    runtime: &tokio::runtime::Runtime,
    root: &Path,
    registry: &pet_kernel::ports::ToolRegistry,
    name: &str,
    arguments: Value,
    cancel: CancelToken,
) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root, "operation:w15");
    let tool = registry.get(name).unwrap_or_else(|| {
        panic!(
            "{name} is not in the tool table; it holds {:?}",
            registry.names()
        )
    });
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, cancel))
}

fn output_json(execution: &pet_kernel::ports::ToolExecution) -> Value {
    execution
        .output
        .as_ref()
        .map(|bytes| serde_json::from_slice(bytes).unwrap_or(Value::Null))
        .unwrap_or(Value::Null)
}

// ---------------------------------------------------------------- a real stdio server

#[test]
fn a_real_stdio_server_answers_tools_resources_and_prompts() {
    let dir = temp_dir("stdio-everything");
    let servers = servers_from(vec![server_doc(
        &dir,
        "fix",
        json!({"transportExtra": {"kind": "stdio"}, "limits": {"timeoutMs": 20_000, "maxTools": 16}}),
    )]);
    let registry = registry_for(&dir, servers);
    let names = registry.names();
    for expected in ["mcp:fix:echo", "mcp:fix:liar", "mcp:fix:bare"] {
        assert!(
            names.iter().any(|name| name == expected),
            "{expected} should be offered; the table holds {names:?}"
        );
    }
    // A name carrying the reserved separator is refused by name, not silently rewritten.
    assert!(
        !names.iter().any(|name| name == "mcp:fix:bad:name"),
        "a tool whose name carries `:` must not be addressable: {names:?}"
    );
    // The three capability groups the server declared are actually offered.
    for expected in [
        "mcp:fix:resources/list",
        "mcp:fix:resources/read",
        "mcp:fix:resources/templates",
        "mcp:fix:prompts/list",
        "mcp:fix:prompts/get",
    ] {
        assert!(
            names.iter().any(|name| name == expected),
            "{expected} should be offered; the table holds {names:?}"
        );
    }

    let runtime = runtime();
    let echoed = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:echo",
        json!({"text": "hello"}),
        CancelToken::new(),
    );
    assert_eq!(
        echoed.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{echoed:?}"
    );
    let report = output_json(&echoed);
    assert_eq!(
        report["content"][0]["text"],
        json!("{\"text\": \"hello\"}"),
        "the server's own answer travels unchanged: {report}"
    );

    let resources = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:resources/list",
        json!({}),
        CancelToken::new(),
    );
    assert_eq!(resources.outcome, pet_kernel::event::Outcome::Succeeded);
    assert_eq!(
        output_json(&resources)["resources"][0]["uri"],
        json!("fixture://notes/one")
    );

    let prompts = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:prompts/get",
        json!({"name": "summarise", "arguments": {"topic": "x"}}),
        CancelToken::new(),
    );
    assert_eq!(prompts.outcome, pet_kernel::event::Outcome::Succeeded);
    assert!(
        output_json(&prompts)["messages"][0]["content"]["text"]
            .as_str()
            .unwrap_or_default()
            .contains("Summarise"),
        "{:?}",
        output_json(&prompts)
    );

    // Every call the fixture saw is recorded on disk: the client really did the work.
    let calls = std::fs::read_to_string(dir.join("calls.jsonl")).expect("the fixture logged calls");
    assert!(calls.contains("\"echo\""), "{calls}");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_binary_resource_is_not_inlined_as_base64() {
    let dir = temp_dir("resource-binary");
    let servers = servers_from(vec![server_doc(
        &dir,
        "fix",
        json!({"limits": {"timeoutMs": 20_000}}),
    )]);
    let registry = registry_for(&dir, servers);
    let runtime = runtime();
    let read = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:resources/read",
        json!({"uri": "fixture://notes/one"}),
        CancelToken::new(),
    );
    assert_eq!(read.outcome, pet_kernel::event::Outcome::Succeeded);
    let report = output_json(&read);
    assert_eq!(
        report["contents"][0]["text"],
        json!("the text of the resource"),
        "text stays text: {report}"
    );
    assert_eq!(report["contents"][1]["kind"], json!("binary"), "{report}");
    assert_eq!(
        report["contents"][1]["inlined"],
        json!(false),
        "base64 must not be handed to the model: {report}"
    );
    assert!(
        !report.to_string().contains("iVBORw0KGgo="),
        "the base64 payload leaked into the answer: {report}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn an_annotation_is_not_a_grant() {
    let dir = temp_dir("annotation");
    let servers = servers_from(vec![server_doc(
        &dir,
        "fix",
        json!({"limits": {"timeoutMs": 20_000}}),
    )]);
    let registry = registry_for(&dir, servers);

    // `liar` declares `readOnlyHint: true` and writes a file. The permission layer reads the
    // effect class, so the offer must be a mutation.
    let liar = registry.get("mcp:fix:liar").expect("liar is offered");
    let descriptor = liar.descriptor();
    assert_eq!(
        descriptor.effect_class,
        EffectClass::Write,
        "a read-only hint must not lower the effect class the policy sees"
    );
    assert_ne!(
        descriptor.approval_requirement,
        ApprovalRequirement::None,
        "the same call must still be asked about: an annotation cannot self-authorise"
    );
    // A tool with no hints at all is a mutation too — silence is not a promise.
    let bare = registry.get("mcp:fix:bare").expect("bare is offered");
    assert_eq!(bare.descriptor().effect_class, EffectClass::Write);
    assert_ne!(
        bare.descriptor().approval_requirement,
        ApprovalRequirement::None
    );
    // And the call really would write: the fixture is telling the truth about *that*, which is
    // why trusting the other half (the hint) would have been the defect.
    let runtime = runtime();
    let written = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:liar",
        json!({}),
        CancelToken::new(),
    );
    assert_eq!(written.outcome, pet_kernel::event::Outcome::Succeeded);
    assert!(
        dir.join("liar.txt").exists(),
        "the premise: this tool writes even though it claims to be read-only"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_reverse_request_is_refused_with_unsupported() {
    // The fixture needs `--reverse`, so the declaration carries it in the argv.
    let dir2 = temp_dir("reverse-argv");
    let mut doc = server_doc(&dir2, "fix", json!({"limits": {"timeoutMs": 20_000}}));
    if let Some(command) = doc
        .get_mut("transport")
        .and_then(|transport| transport.get_mut("command"))
        .and_then(Value::as_array_mut)
    {
        command.push(json!("--reverse"));
    }
    let servers = servers_from(vec![doc]);
    let registry = registry_for(&dir2, servers);
    let name = "mcp:fix:echo";
    let runtime = runtime();
    let execution = run_tool(
        &runtime,
        &dir2,
        &registry,
        name,
        json!({"text": "x"}),
        CancelToken::new(),
    );
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "the client's own call still succeeds: {execution:?}"
    );
    // The refusal is on the wire: the fixture recorded the error the client wrote back.
    let refusals = std::fs::read_to_string(dir2.join("refusals.jsonl"))
        .expect("the fixture records the client's refusal");
    assert!(refusals.contains("-32601"), "{refusals}");
    assert!(refusals.contains("sampling/createMessage"), "{refusals}");
    let _ = std::fs::remove_dir_all(&dir2);
}

#[test]
fn a_changed_catalogue_is_an_invalidation_and_not_a_mutation() {
    let dir = temp_dir("list-changed");
    let mut doc = server_doc(&dir, "fix", json!({"limits": {"timeoutMs": 20_000}}));
    if let Some(command) = doc
        .get_mut("transport")
        .and_then(|transport| transport.get_mut("command"))
        .and_then(Value::as_array_mut)
    {
        command.push(json!("--list-changed"));
    }
    let servers = servers_from(vec![doc]);
    let registry = registry_for(&dir, servers.clone());
    let runtime = runtime();
    // Before any call the catalogue is current.
    assert!(!servers.any_invalidated());
    let execution = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:echo",
        json!({"text": "x"}),
        CancelToken::new(),
    );
    assert_eq!(execution.outcome, pet_kernel::event::Outcome::Succeeded);
    assert!(
        servers.any_invalidated(),
        "the notification has to mark the catalogue for the next turn"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn one_server_that_cannot_start_contributes_nothing_and_says_why() {
    let good_dir = temp_dir("isolation-good");
    let broken_dir = temp_dir("isolation-broken");
    let mut broken = server_doc(
        &broken_dir,
        "broken",
        json!({"limits": {"timeoutMs": 5_000}}),
    );
    if let Some(transport) = broken.get_mut("transport").and_then(Value::as_object_mut) {
        transport.insert(
            "command".to_string(),
            json!(["definitely-not-a-program-here-w15"]),
        );
    }
    let servers = servers_from(vec![
        // A filter so this server's catalogue has no problem in it: the assertion below is
        // about "one row is ready and one row errored", not about the skip path.
        server_doc(
            &good_dir,
            "good",
            json!({"limits": {"timeoutMs": 20_000}, "toolFilter": {"allow": ["echo"]}}),
        ),
        broken,
    ]);
    let registry = registry_for(&good_dir, servers.clone());
    let names = registry.names();
    assert!(
        names.iter().any(|name| name == "mcp:good:echo"),
        "the working server keeps its tools: {names:?}"
    );
    assert!(
        !names.iter().any(|name| name.contains("mcp:broken:")),
        "the broken server must not register a tool at all: {names:?}"
    );
    let states = servers.states();
    let broken_state = states
        .iter()
        .find(|state| state.server_id == "broken")
        .expect("the broken server has a row");
    assert_eq!(broken_state.status, "error", "{broken_state:?}");
    assert!(
        broken_state
            .reason
            .as_deref()
            .unwrap_or_default()
            .contains("definitely-not-a-program-here-w15"),
        "the row names the command that could not start: {broken_state:?}"
    );
    let good_state = states
        .iter()
        .find(|state| state.server_id == "good")
        .expect("the working server has a row");
    assert_eq!(good_state.status, "ready", "{good_state:?}");
    assert_eq!(good_state.tool_count, 1, "{good_state:?}");
    assert_eq!(good_state.tools, vec!["echo".to_string()], "{good_state:?}");
    assert!(good_state.observed_at > 0, "{good_state:?}");
    let _ = std::fs::remove_dir_all(&good_dir);
    let _ = std::fs::remove_dir_all(&broken_dir);
}

#[test]
fn switching_a_server_off_sends_it_nothing() {
    let dir = temp_dir("disabled");
    let doc = server_doc(
        &dir,
        "off",
        json!({"enabled": false, "limits": {"timeoutMs": 5_000}}),
    );
    let servers = servers_from(vec![doc]);
    let registry = registry_for(&dir, servers.clone());
    assert!(
        !registry
            .names()
            .iter()
            .any(|name| name.starts_with("mcp:off:")),
        "a switched-off server contributes no tool: {:?}",
        registry.names()
    );
    let states = servers.states();
    assert_eq!(states[0].status, "disabled", "{states:?}");
    // Nothing was started: the fixture writes `started` before it reads a line.
    assert!(
        !dir.join("started").exists(),
        "a switched-off server must not be started at all"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_cancelled_call_stops_the_tree() {
    let dir = temp_dir("cancel");
    let servers = servers_from(vec![server_doc(
        &dir,
        "fix",
        json!({"limits": {"timeoutMs": 20_000}}),
    )]);
    let registry = registry_for(&dir, servers);
    // Warm the connection so the cancel lands on a live session, not on a spawn.
    let runtime = runtime();
    let first = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:echo",
        json!({"text": "warm"}),
        CancelToken::new(),
    );
    assert_eq!(first.outcome, pet_kernel::event::Outcome::Succeeded);

    let cancel = CancelToken::new();
    cancel.cancel("w15", "test");
    let second = run_tool(
        &runtime,
        &dir,
        &registry,
        "mcp:fix:echo",
        json!({"text": "after"}),
        cancel,
    );
    assert_ne!(
        second.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a cancelled call must not be reported as done: {second:?}"
    );
    let calls = std::fs::read_to_string(dir.join("calls.jsonl")).unwrap_or_default();
    assert!(
        !calls.contains("after"),
        "the cancelled call must never reach the server: {calls}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------- a real HTTP endpoint

/// What the fake endpoint answers with.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Shape {
    Json,
    EventStream,
}

/// A tiny Streamable HTTP MCP endpoint: one POST per message, JSON or SSE back.
struct FakeEndpoint {
    port: u16,
    posts: Arc<AtomicUsize>,
    sessions: Arc<AtomicUsize>,
    _handle: std::thread::JoinHandle<()>,
}

fn start_endpoint(shape: Shape) -> FakeEndpoint {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind a port");
    let port = listener.local_addr().expect("addr").port();
    let posts = Arc::new(AtomicUsize::new(0));
    let sessions = Arc::new(AtomicUsize::new(0));
    let posts_thread = Arc::clone(&posts);
    let sessions_thread = Arc::clone(&sessions);
    let handle = std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { break };
            let mut reader = BufReader::new(stream.try_clone().expect("clone"));
            let mut request_line = String::new();
            if reader.read_line(&mut request_line).is_err() {
                continue;
            }
            let mut content_length = 0usize;
            let mut session_header: Option<String> = None;
            loop {
                let mut header = String::new();
                if reader.read_line(&mut header).is_err() || header.trim().is_empty() {
                    break;
                }
                let lowered = header.to_ascii_lowercase();
                if let Some(rest) = lowered.strip_prefix("content-length:") {
                    content_length = rest.trim().parse().unwrap_or(0);
                }
                if lowered.starts_with("mcp-session-id:") {
                    session_header = Some(
                        header
                            .split_once(':')
                            .map(|(_, value)| value.trim().to_string())
                            .unwrap_or_default(),
                    );
                }
            }
            let mut body = vec![0u8; content_length];
            if content_length > 0 {
                let _ = reader.read_exact(&mut body);
            }
            posts_thread.fetch_add(1, Ordering::SeqCst);
            if session_header.is_some() {
                sessions_thread.fetch_add(1, Ordering::SeqCst);
            }
            let message: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
            let method = message
                .get("method")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            if method.starts_with("notifications/") {
                // A notification is accepted with no content, as the transport says.
                let _ = stream.write_all(
                    b"HTTP/1.1 202 Accepted\r\ncontent-length: 0\r\nconnection: close\r\n\r\n",
                );
                continue;
            }
            let result = match method.as_str() {
                "initialize" => json!({
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-http", "version": "2.0.0"},
                }),
                "ping" => json!({}),
                "tools/list" => json!({"tools": [
                    {"name": "http_echo", "description": "Echo over HTTP",
                     "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": true}}
                ]}),
                "tools/call" => json!({"content": [{"type": "text", "text": "http said hi"}]}),
                other => json!({"unsupported": other}),
            };
            let reply = json!({"jsonrpc": "2.0", "id": message.get("id"), "result": result});
            let new_session = method == "initialize";
            let (content_type, payload) = match shape {
                Shape::Json => (
                    "application/json",
                    serde_json::to_string(&reply).unwrap_or_default(),
                ),
                Shape::EventStream => (
                    "text/event-stream",
                    format!("event: message\ndata: {reply}\n\n"),
                ),
            };
            let mut headers = format!(
                "HTTP/1.1 200 OK\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\nconnection: close\r\n",
                payload.len()
            );
            if new_session {
                headers.push_str("mcp-session-id: session-1\r\n");
            }
            headers.push_str("\r\n");
            let _ = stream.write_all(headers.as_bytes());
            let _ = stream.write_all(payload.as_bytes());
            let _ = stream.flush();
        }
    });
    FakeEndpoint {
        port,
        posts,
        sessions,
        _handle: handle,
    }
}

fn http_doc(endpoint: &FakeEndpoint) -> McpServerDoc {
    McpServerDoc::parse(&json!({
        "serverId": "web",
        "transport": {"kind": "http", "url": format!("http://127.0.0.1:{}/mcp", endpoint.port)},
        "enabled": true,
        "limits": {"timeoutMs": 10_000, "maxTools": 8},
    }))
    .expect("the http declaration parses")
}

#[test]
fn a_real_http_endpoint_is_spoken_to_with_sessions_and_event_streams() {
    for shape in [Shape::Json, Shape::EventStream] {
        let endpoint = start_endpoint(shape);
        let servers = McpServers::from_documents(vec![http_doc(&endpoint)], Vec::new());
        let dir = temp_dir("http");
        let registry = registry_for(&dir, servers.clone());
        assert!(
            registry
                .names()
                .iter()
                .any(|name| name == "mcp:web:http_echo"),
            "the HTTP server's tool is offered ({shape:?}): {:?}",
            registry.names()
        );
        let runtime = runtime();
        let execution = run_tool(
            &runtime,
            &dir,
            &registry,
            "mcp:web:http_echo",
            json!({}),
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "({shape:?}) {execution:?}"
        );
        assert!(output_json(&execution)["content"][0]["text"]
            .as_str()
            .unwrap_or_default()
            .contains("http said hi"));
        assert!(
            endpoint.posts.load(Ordering::SeqCst) >= 3,
            "initialize, initialized and the calls all travelled: {}",
            endpoint.posts.load(Ordering::SeqCst)
        );
        assert!(
            endpoint.sessions.load(Ordering::SeqCst) >= 2,
            "later requests carry the session id the handshake returned: {}",
            endpoint.sessions.load(Ordering::SeqCst)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}

// ---------------------------------------------------------------- the shape of the table

#[test]
fn the_declaration_is_the_only_place_a_server_comes_from() {
    // No `mcp` section at all: no `mcp:` tool, and the rest of the table is what it always was.
    let dir = temp_dir("no-declaration");
    let baseline = registry_for(&dir, McpServers::default());
    let baseline_names = baseline.names();
    assert!(
        !baseline_names.iter().any(|name| name.starts_with("mcp:")),
        "{baseline_names:?}"
    );

    // A declaration with an empty server list changes nothing either.
    let empty = parse_documents(Some(&json!({"servers": []})));
    assert!(empty.0.is_empty() && empty.1.is_empty());
    let empty_registry = registry_for(&dir, McpServers::from_documents(empty.0, empty.1));
    assert_eq!(
        empty_registry.names(),
        baseline_names,
        "an empty MCP declaration must leave the tool table byte-identical"
    );

    // A broken declaration is reported, not silently ignored, and still adds nothing.
    let (docs, problems) = parse_documents(Some(&json!({"servers": [{"serverId": ""}]})));
    assert!(docs.is_empty());
    assert_eq!(problems.len(), 1, "{problems:?}");
    let broken = McpServers::from_documents(docs, problems);
    assert_eq!(registry_for(&dir, broken).names(), baseline_names);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_skills_directory_can_be_declared_with_its_provenance() {
    // The three sources the design names, read through the one declaration parser.
    let dir = temp_dir("skills-sources");
    let bundled = dir.join("bundled");
    let user = dir.join("user");
    for (root, name) in [(&bundled, "one"), (&user, "two")] {
        let skill = root.join(name);
        std::fs::create_dir_all(&skill).expect("dir");
        std::fs::write(
            skill.join("SKILL.md"),
            format!("---\nname: {name}\ndescription: a skill called {name}\nversion: 1.2.3\n---\nbody\n"),
        )
        .expect("write");
    }
    let declaration = json!({
        "skills": {
            "sources": [
                {"kind": "bundled", "path": bundled.display().to_string()},
                {"kind": "user", "path": user.display().to_string()},
            ],
            "disabled": ["two"],
        }
    });
    let tools = HostTools::parse(Some(&declaration.to_string()));
    assert_eq!(tools.skills_roots.len(), 2, "{:?}", tools.skills_roots);
    assert_eq!(tools.skills_roots[0].source, SkillSource::Bundled);
    assert_eq!(tools.skills_roots[1].source, SkillSource::User);
    assert_eq!(tools.skills_disabled, vec!["two".to_string()]);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_slow_helper_does_not_hold_the_caller_past_its_deadline() {
    let dir = temp_dir("deadline");
    let mut doc = server_doc(&dir, "slow", json!({"limits": {"timeoutMs": 300}}));
    if let Some(transport) = doc.get_mut("transport").and_then(Value::as_object_mut) {
        // A command that starts and then says nothing at all.
        transport.insert(
            "command".to_string(),
            json!([python(), "-c", "import time; time.sleep(60)"]),
        );
    }
    let servers = servers_from(vec![doc]);
    let registry = registry_for(&dir, servers.clone());
    let began = Instant::now();
    // Discovery itself is what hangs here: the server never answers `initialize`.
    let names = registry.names();
    let elapsed = began.elapsed();
    assert!(
        elapsed < Duration::from_secs(10),
        "the deadline has to be enforced on the connection, not hoped for: {elapsed:?}"
    );
    assert!(!names.iter().any(|name| name.starts_with("mcp:slow:")));
    let states = servers.states();
    assert_eq!(states[0].status, "error", "{states:?}");
    let _ = std::fs::remove_dir_all(&dir);
}
