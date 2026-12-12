//! X1 red tests, TIER A: every assertion below rides the wire and the command line that
//! exist today, so this file compiles and runs against the tree as it is.
//!
//! Authority: `docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.7 (X1). A test that names a Rust
//! symbol X1 has not added does not fail — it stops `cargo test -p pet-harness` from building
//! and takes every other test in the crate with it, which is "no signal" wearing the word
//! "red". So Tier A is only the part that watches the outside: `pet-harness acp --stdio` on
//! stdin/stdout, plus the same `--provider` / `--capabilities` flags the product passes.
//! Anything needing a new type or a new public helper belongs in Tier B.
//!
//! ## Running it
//!
//! ```text
//! cp evidence/45/acp-images-repro/X1-RED-TESTS-TIER-A.rs \
//!    worktrees/harness-4.5/crates/pet-harness/tests/x1_acp_images.rs
//! cd worktrees/harness-4.5
//! cargo test -p pet-harness --test x1_acp_images -- --nocapture --test-threads=1
//! ```
//!
//! `--test-threads=1` is not cosmetic: each test spawns two or three gateway processes and
//! binds a loopback port, and a serial run makes a failure's stderr tail belong to the test
//! that printed it. The file itself writes nothing outside the OS temp dir.
//!
//! Status: **compiled and run by nobody yet.** Written against sources read on 2026-11-18;
//! `X1-RED-REPORT.md` carries the file:line behind each fact used here. A compile error is a
//! fact about this draft, not about X1.
//!
//! ## What "red" means here, per test
//!
//! | test | today (read from the source, not measured by running) |
//! |---|---|
//! | `x1_gateway_declares_what_it_accepts` | `promptCapabilities.image` is `false` (`acp.rs:204`) |
//! | `x1_a_pure_image_prompt_is_a_turn` | refused `-32602` `data.unsupported = "content.image"` (`acp.rs:380`, `acp.rs:940`); and behind that refusal, `run_once` still refuses a payload with no `text` (`lib.rs:1644`) |
//! | `x1_text_with_two_images_is_one_turn` | the same blanket `content.image` refusal |
//! | `x1_bad_images_are_refused_per_block_and_nothing_runs` | all eleven faults answer the one reason `content.image`, so the three classes §16.7 names are indistinguishable. Note the second gap this exposes: `pet-kernel/src/media.rs:396` returns a picture under the byte budget **without decoding it**, so a truncated PNG would be sent rather than refused — refusing truncation by name therefore needs a full decode at the image adapter, not a bigger budget |
//! | `x1_endpoint_receives_real_image_bytes` | zero HTTP requests: the prompt is refused before a turn exists |
//! | `x1_the_three_states_are_sent_differently` | the same: all three are refused at acceptance. The *loop* half is already green (`tests/provider_image_wire.rs`), so this test is precisely the missing join |
//! | `x1_a_four_k_screenshot_is_scaled_before_it_is_sent` | zero HTTP requests |
//! | `x1_same_submission_with_a_different_image_conflicts` | the first prompt is refused, and `acp.rs:511` replays any repeated `submissionId` from the in-process record without looking at the payload — so even after images are carried, the second picture would be answered as if it had been seen |
//! | `x1_the_test_encoder_agrees_with_the_crate` | **passes today.** It is the suite's own fixture: it proves the hand-written encoder used by the wire assertions is RFC 4648, so a failure in the tests above is about the product |
//!
//! ## What is deliberately not here
//!
//! * **Restart replay of the picture** (§16.7: "ACP load 从带租约的 referenced blob 读回图片…
//!   缺图明说、零模型请求"). It needs an agreement on *which* field of the replayed
//!   `user_message_chunk` names the attachment. Inventing one here would make the test assert
//!   this draft's guess instead of the design, so it stays out until that shape is decided.
//! * **`fs.write` and other tools**: X1 is about pictures, and a tool call would add a second
//!   reason for a body to differ.
//! * **Anything that would let a broken picture reach a model.** Every bad-image case asserts
//!   a refusal, and the scripted provider is a file on disk, not a network endpoint.
//!
//! ## Fixtures are read, never generated
//!
//! The bytes come from `evidence/45/acp-images-repro/fixtures/` — nine files, sha256-pinned by
//! that directory's `manifest.json`. This test deliberately does not draw its own pictures: a
//! second set of fixtures would be a second set of facts, and the manifest would stop being the
//! thing under test. The path is resolved from `CARGO_MANIFEST_DIR`, never from a drive letter,
//! and `PET_X1_FIXTURES` overrides it for a checkout somewhere else.

use std::collections::BTreeSet;
use std::io::{BufRead, BufReader, Write};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Receiver};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_providers::{Script, ScriptedTurn};

// ---------------------------------------------------------------------------------------
// Fixtures: the nine files the manifest pins, resolved without a hard-coded drive.
// ---------------------------------------------------------------------------------------

const FIXTURES: [&str; 9] = [
    "mime-lie-jpeg-in.png",
    "mime-lie-png-in.jpg",
    "not-an-image.png",
    "portrait-512x384.jpg",
    "portrait-512x384.png",
    "screenshot-3840x2160.png",
    "tiny-1x1.png",
    "truncated.jpg",
    "truncated.png",
];

fn fixtures_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("PET_X1_FIXTURES") {
        return check_fixtures(PathBuf::from(dir));
    }
    // The crate sits at `<repo>/worktrees/harness-4.5/crates/pet-harness` and the pictures at
    // `<repo>/evidence/45/acp-images-repro/fixtures`: four levels up. The second candidate is
    // the same crate checked out directly under a repo root, which is how a bisect or a plain
    // `cargo test` in a copied tree looks.
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let candidates = [
        manifest.join("../../../../evidence/45/acp-images-repro/fixtures"),
        manifest.join("../../../evidence/45/acp-images-repro/fixtures"),
    ];
    for candidate in &candidates {
        if candidate.is_dir() {
            return check_fixtures(candidate.clone());
        }
    }
    panic!(
        "no fixture directory: tried {candidates:?}. Set PET_X1_FIXTURES to \
         evidence/45/acp-images-repro/fixtures"
    )
}

/// Names the missing files instead of letting the first read fail with a bare `NotFound`.
fn check_fixtures(dir: PathBuf) -> PathBuf {
    let missing: Vec<&str> = FIXTURES
        .iter()
        .copied()
        .filter(|name| !dir.join(name).is_file())
        .collect();
    assert!(
        missing.is_empty(),
        "{} is missing {missing:?}; the manifest in that directory is the fixture list",
        dir.display()
    );
    dir
}

fn fixture_bytes(name: &str) -> Vec<u8> {
    let path = fixtures_dir().join(name);
    std::fs::read(&path)
        .unwrap_or_else(|error| panic!("fixture {} cannot be read: {error}", path.display()))
}

/// A fixture as the wire wants it: the declared mime, and the base64 the client sends.
/// `declared_mime` is the sender's *claim*; the bytes are what decide.
fn image_block(name: &str, declared_mime: &str) -> Value {
    // Exactly the three fields ACP defines for an image block. An extra key would be accepted
    // by this file's raw client and rejected by the reference SDK, so the test would be
    // proving a shape no real client sends.
    json!({
        "type": "image",
        "mimeType": declared_mime,
        "data": base64_encode(&fixture_bytes(name)),
    })
}

/// An independent encoder, written out rather than imported.
///
/// `pet_kernel::base64` says so itself: a test that reused it "would only prove the function
/// is self-consistent", and `tests/provider_image_wire.rs` hand-rolls one for the same reason.
/// The one thing this buys is that the endpoint test's assertion is a *check* on what left the
/// process; `x1_the_test_encoder_agrees_with_the_crate` keeps the two honest.
fn base64_encode(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = ((b[0] as u32) << 16) | ((b[1] as u32) << 8) | b[2] as u32;
        out.push(ALPHABET[(n >> 18) as usize & 63] as char);
        out.push(ALPHABET[(n >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 {
            ALPHABET[(n >> 6) as usize & 63] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            ALPHABET[n as usize & 63] as char
        } else {
            '='
        });
    }
    out
}

// ---------------------------------------------------------------------------------------
// The client: wire only, following `tests/h0_w18_d8_acp.rs` (spawn / request / notifications).
// Nothing here shares a Rust type with the gateway.
// ---------------------------------------------------------------------------------------

/// The environment variable the loopback provider's key is read from.
///
/// Named rather than defaulting to `OPENAI_API_KEY`, so a developer machine that exports a
/// real key does not hand it to this test's endpoint.
const LOOPBACK_KEY_ENV: &str = "PET_X1_LOOPBACK_KEY";

/// What the endpoint is allowed to do. Declaring the two facts this file does not test keeps
/// the request body free of tools and reasoning fields, so a body difference means pictures.
const CAPS_IMAGE_SUPPORTED: &str =
    r#"{"imageInput": "supported", "toolCalling": "unsupported", "thinking": "unsupported"}"#;
const CAPS_IMAGE_UNSUPPORTED: &str =
    r#"{"imageInput": "unsupported", "toolCalling": "unsupported", "thinking": "unsupported"}"#;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-harness-x1-images-{label}-{}-{}",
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

/// Ends a test's gateway before its root goes.
///
/// On Windows a store file still held open cannot be deleted, so a test that removed the root
/// with the process alive would leak a temp directory per run — silently, because the removal
/// result is discarded either way.
fn finish(client: Client, root: &Path) {
    drop(client);
    let _ = std::fs::remove_dir_all(root);
}

/// A minimal ACP client: one line out, one line in, and a buffer for everything else.
struct Client {
    child: Child,
    stdin: ChildStdin,
    lines: Receiver<String>,
    /// The gateway's stderr, drained on its own thread. It is where `--provider` and
    /// `--capabilities` say which declaration won, so a failure can quote it.
    diagnostics: Receiver<String>,
    seen: Vec<Value>,
    next_id: u64,
}

impl Client {
    /// `script`: `Some` for the scripted provider — the wire tests that do not care which
    /// model answers. `None` leaves the provider entirely to `flags`.
    fn spawn(
        root: &Path,
        script: Option<&Path>,
        approval: &str,
        flags: &[(&str, &str)],
        env: &[(&str, &str)],
    ) -> Client {
        let mut command = Command::new(binary());
        command
            .arg("acp")
            .arg("--stdio")
            .arg("--root")
            .arg(root)
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--approval")
            .arg(approval);
        if let Some(script) = script {
            command.arg("--script").arg(script);
        }
        for (flag, value) in flags {
            command.arg(flag).arg(value);
        }
        for (name, value) in env {
            command.env(name, value);
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("the gateway starts");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
        let stderr = child.stderr.take().expect("stderr");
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
        let (note_tx, diagnostics) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                if note_tx.send(line).is_err() {
                    break;
                }
            }
        });
        Client {
            child,
            stdin,
            lines,
            diagnostics,
            seen: Vec::new(),
            next_id: 1,
        }
    }

    /// The scripted-provider shorthand the wire tests use.
    fn scripted(root: &Path, script: &Path, approval: &str) -> Client {
        Client::spawn(root, Some(script), approval, &[], &[])
    }

    fn send(&mut self, message: Value) {
        let mut line = message.to_string();
        line.push('\n');
        self.stdin
            .write_all(line.as_bytes())
            .expect("the gateway is still reading");
        self.stdin.flush().expect("flush");
    }

    fn diagnostic_tail(&self) -> String {
        let mut text = String::new();
        while let Ok(line) = self.diagnostics.try_recv() {
            text.push_str(&line);
            text.push('\n');
        }
        text
    }

    /// Sends a request and reads until its reply, recording every frame on the way.
    fn request(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        loop {
            let line = match self.lines.recv_timeout(Duration::from_secs(120)) {
                Ok(line) => line,
                Err(error) => panic!(
                    "no reply for {method} id {id} ({error}); gateway said:\n{}",
                    self.diagnostic_tail()
                ),
            };
            let frame: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
            if frame.get("id") == Some(&json!(id)) && frame.get("method").is_none() {
                return frame;
            }
            self.seen.push(frame);
        }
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
        let session = self.request("session/new", json!({"cwd": ".", "mcpServers": []}));
        session["result"]["sessionId"]
            .as_str()
            .expect("a session id")
            .to_string()
    }

    fn initialize_only(&mut self) -> Value {
        self.request(
            "initialize",
            json!({
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false},
                                       "terminal": false},
            }),
        )
    }

    /// The notifications this session received, of one kind.
    fn updates(&self, session: &str, kind: &str) -> Vec<Value> {
        self.seen
            .iter()
            .filter(|frame| {
                frame.get("method").and_then(Value::as_str) == Some("session/update")
                    && frame["params"]["sessionId"] == json!(session)
                    && frame["params"]["update"]["sessionUpdate"] == json!(kind)
            })
            .cloned()
            .collect()
    }

    fn text_of(updates: &[Value]) -> String {
        updates
            .iter()
            .filter_map(|frame| frame["params"]["update"]["content"]["text"].as_str())
            .collect()
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// True when the gateway answered a prompt with neither a turn nor a replay of one.
///
/// Two shapes are refusals on this surface today: a JSON-RPC error frame (the pre-turn checks,
/// `acp.rs:372`) and a `refusal` stop reason (`turn_request`'s own errors come back that way,
/// `acp.rs:621`). A test that demanded only one of them would be choosing the implementation.
fn refused(reply: &Value) -> bool {
    reply.get("error").is_some() || reply["result"]["stopReason"] == json!("refusal")
}

// ---------------------------------------------------------------------------------------
// A loopback endpoint: the adapter's own contract, captured as the body it writes.
// ---------------------------------------------------------------------------------------

/// An OpenAI-compatible endpoint that records every request body and answers with one
/// streamed chunk.
///
/// It runs on its own OS thread with its own current-thread runtime on purpose: the client
/// above is a blocking reader, so an endpoint sharing the test's async runtime would be
/// starved the moment a test waits for a frame. Nothing here decides what a picture looks
/// like — it only keeps the bytes this process chose to send.
struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
    connections: Arc<AtomicUsize>,
}

impl Endpoint {
    fn start() -> Endpoint {
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let connections = Arc::new(AtomicUsize::new(0));
        let (address_tx, address_rx) = channel::<SocketAddr>();
        let serving = Arc::clone(&bodies);
        let counting = Arc::clone(&connections);
        std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("a runtime for the loopback endpoint");
            runtime.block_on(async move {
                let listener = TcpListener::bind("127.0.0.1:0")
                    .await
                    .expect("bind loopback");
                let address = listener.local_addr().expect("local address");
                if address_tx.send(address).is_err() {
                    return;
                }
                loop {
                    let Ok((stream, _)) = listener.accept().await else {
                        return;
                    };
                    counting.fetch_add(1, Ordering::SeqCst);
                    let recorded = Arc::clone(&serving);
                    tokio::spawn(async move {
                        let Some((mut stream, body)) = read_http_request(stream).await else {
                            return;
                        };
                        recorded.lock().expect("bodies").push(body);
                        let chunk = json!({
                            "id": "chatcmpl-x1",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0,
                                         "delta": {"role": "assistant",
                                                   "content": "I looked at it."},
                                         "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                      "total_tokens": 14},
                        });
                        let payload = format!("data: {chunk}\n\ndata: [DONE]\n\n");
                        let response = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                            payload.len()
                        );
                        let _ = stream.write_all(response.as_bytes()).await;
                        let _ = stream.flush().await;
                        let _ = stream.shutdown().await;
                    });
                }
            });
        });
        let address = address_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the loopback endpoint starts");
        Endpoint {
            base_url: format!("http://{address}"),
            bodies,
            connections,
        }
    }

    fn requests(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    fn bodies(&self) -> Vec<String> {
        self.bodies.lock().expect("bodies").clone()
    }

    /// The body that carried `marker`, newest first, so a retried request cannot be confused
    /// with the first one. `None` here means the marker never left the process.
    fn body_for(&self, marker: &str) -> Option<String> {
        self.bodies()
            .into_iter()
            .rev()
            .find(|body| body.contains(marker))
    }
}

/// The request head and body, from `tests/provider_image_wire.rs` (unchanged).
async fn read_http_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8_192];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    Some((
        stream,
        String::from_utf8_lossy(&buffer[head_end..]).to_string(),
    ))
}

/// One gateway, one turn, one picture — with text, so that a failure is about the picture and
/// not about an empty prompt. Returns the marker the request body will carry and the reply.
fn one_turn_with_image(
    endpoint: &Endpoint,
    label: &str,
    fixture: &str,
    declared_mime: &str,
    capabilities: Option<&str>,
) -> (String, Value) {
    let root = temp_dir(label);
    let marker = format!("marker-{label}");
    let mut flags: Vec<(&str, &str)> = vec![
        ("--provider", "openai"),
        ("--model", "loopback-model"),
        ("--base-url", endpoint.base_url.as_str()),
        ("--api-key-env", LOOPBACK_KEY_ENV),
        // Declared limits keep the adapter from calling `GET /models`, so the endpoint sees
        // exactly one kind of request.
        ("--context-window", "131072"),
        ("--max-output-tokens", "8192"),
    ];
    if let Some(capabilities) = capabilities {
        flags.push(("--capabilities", capabilities));
    }
    let mut client = Client::spawn(
        &root,
        None,
        "allow",
        &flags,
        &[(LOOPBACK_KEY_ENV, "sk-test-not-a-real-key")],
    );
    let session = client.handshake();
    let reply = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [
                {"type": "text", "text": marker},
                image_block(fixture, declared_mime),
            ],
            "_meta": {"submissionId": format!("x1-{label}")},
        }),
    );
    finish(client, &root);
    (marker, reply)
}

// ---------------------------------------------------------------------------------------
// 1. Capability: what the gateway accepts and the model can see are two facts.
// ---------------------------------------------------------------------------------------

/// §16.7 X1: "ACP 接通后 image=true 表示能接收/保存/传递，不代表模型必看见". This is the first
/// of those two facts, and it is the gateway's own claim about itself.
///
/// Audio stays `false`: §16.7 does not put audio in scope, and a test that quietly widened it
/// would be asking for a different feature. Note the collateral this implies — two existing
/// tests assert the opposite today (`h0_w18_d8_acp.rs:217`, `h0_w72_acp_external.rs:238` in
/// their `handshake`); the build that makes this file green has to change them, and this file
/// says so rather than quietly disagreeing with the tree.
#[test]
fn x1_gateway_declares_what_it_accepts() {
    let root = temp_dir("declare");
    let script = write_script(&root, vec![ScriptedTurn::text("unused")]);
    let mut client = Client::scripted(&root, &script, "allow");
    let init = client.initialize_only();
    let caps = &init["result"]["agentCapabilities"]["promptCapabilities"];
    assert_eq!(
        caps["image"],
        json!(true),
        "an independent image submission must be accepted, so the gateway must say so: {init}"
    );
    assert_eq!(
        caps["audio"],
        json!(false),
        "audio is not part of X1, and a gateway that claims it has to carry it: {init}"
    );
    finish(client, &root);
}

// ---------------------------------------------------------------------------------------
// 2/3. A pure image, and text plus several images, are ordinary turns.
// ---------------------------------------------------------------------------------------

/// §16.7: "图片独立提交必须能用" — a picture with no text is a submission, not a malformed
/// prompt.
///
/// Two refusals stand in the way, and both are production decisions this test makes visible:
/// `read_prompt`'s block loop answers any non-text block with `content.image` (`acp.rs:940`),
/// and behind it `turn_request` refuses a payload whose `text` is empty (`lib.rs:1644`). The
/// second one is the one a "just accept the block" change would forget.
#[test]
fn x1_a_pure_image_prompt_is_a_turn() {
    let root = temp_dir("pure-image");
    let script = write_script(&root, vec![ScriptedTurn::text("I see a card.")]);
    let mut client = Client::scripted(&root, &script, "allow");
    let session = client.handshake();

    let reply = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [image_block("portrait-512x384.png", "image/png")],
            "_meta": {"submissionId": "x1-pure-image"},
        }),
    );
    assert!(
        !refused(&reply),
        "a pure image submission must be carried, not refused: {reply}"
    );
    assert_eq!(
        reply["result"]["stopReason"],
        json!("end_turn"),
        "the turn ran to completion: {reply}"
    );
    assert!(
        Client::text_of(&client.updates(&session, "agent_message_chunk")).contains("I see a card"),
        "the model's own answer came back"
    );
    finish(client, &root);
}

/// Text plus two pictures in one prompt: the shape a real client sends when a user drops two
/// screenshots and types a sentence.
///
/// The second half is the part that is easy to lose. §16.7: the carrier description "不得冒充
/// 用户说过'分析图片'". So the user message read back after the turn has to be the user's own
/// words — not a caption the gateway wrote about its own cargo.
#[test]
fn x1_text_with_two_images_is_one_turn() {
    let root = temp_dir("text-two-images");
    let script = write_script(&root, vec![ScriptedTurn::text("Two pictures, one answer.")]);
    let mut client = Client::scripted(&root, &script, "allow");
    let session = client.handshake();

    let said = "compare these two";
    let reply = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [
                {"type": "text", "text": said},
                image_block("portrait-512x384.png", "image/png"),
                image_block("portrait-512x384.jpg", "image/jpeg"),
            ],
            "_meta": {"submissionId": "x1-two-images"},
        }),
    );
    assert!(
        !refused(&reply),
        "text plus two images is one turn: {reply}"
    );
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");

    // No restart is needed to check the record: `session/load` projects the same log, and it
    // is the same projection a restarted process would see.
    let loaded = client.request("session/load", json!({"sessionId": session}));
    assert_eq!(
        loaded["result"]["_meta"]["userMessages"],
        json!(1),
        "one prompt is one user message; the pictures ride on it: {loaded}"
    );
    let replayed_user = Client::text_of(&client.updates(&session, "user_message_chunk"));
    assert!(
        replayed_user.contains(said),
        "the user's own words are what is recorded: {replayed_user}"
    );
    // "[image" is the prefix of the harness's own model-facing placeholder
    // (`pet-loop/src/lib.rs:1913`): if it reached the transcript, the carrier narrated.
    for invented in ["分析图片", "[image", "uploaded an image"] {
        assert!(
            !replayed_user.contains(invented),
            "the carrier description must not put words in the user's mouth ({invented}): \
             {replayed_user}"
        );
    }
    finish(client, &root);
}

// ---------------------------------------------------------------------------------------
// 4. Bad pictures are refused per block, by name, and nothing runs.
// ---------------------------------------------------------------------------------------

/// Eleven ways a picture can be broken, from the manifest plus payloads with no file:
///
/// | case | what a header read sees | what a full decode sees |
/// |---|---|---|
/// | `truncated.png` | signature readable, no dimensions the reader trusts | the pixel data is missing |
/// | `truncated.jpg` | markers readable, no dimensions the reader trusts | the scan data is missing |
/// | `mime-lie-png-in.jpg` | 9213 PNG bytes declared `image/jpeg` | decodes fine |
/// | `mime-lie-jpeg-in.png` | 23148 JPEG bytes declared `image/png` | decodes fine |
/// | `not-an-image.png` | no known signature at all | the same |
/// | `b64-invalid-characters` | `@@@ not base64 @@@` | not base64 at all |
/// | `b64-impossible-length` | `"A"` | a one-character group cannot exist |
/// | `b64-padding-in-the-middle` | `AA=A` | padding before the end |
/// | `b64-ascii-image` | `aW1hZ2U=` decodes to `image` | not a picture |
/// | `b64-empty` | zero bytes | nothing to decode |
/// | `b64-png-signature-only` | `iVBORw0KGgo=` is the eight-byte PNG signature and stops there | no header, no chunks |
///
/// Two requirements, and the second is the one that gets skipped:
///
/// 1. **Refused, with nothing run.** Proved the way `h0_w18_d8_acp.rs` proves its dedup case:
///    the script holds exactly one turn, so a good prompt *after* the eleven getting that
///    turn's text means none of them consumed it.
/// 2. **Per block, with the fault named.** §16.7 lists 坏 base64、截断图、MIME 不符 as three
///    different refusals. Collapsing them into one string makes the client unable to tell
///    "this build does not do images" from "your PNG is cut in half" — the same class of lie
///    as a simulated success.
///
/// The decode column is why this is not already covered: `pet-kernel/src/media.rs:396`
/// returns a picture under the byte budget untouched when its header fits, so today a
/// truncated frame is *sent*, not refused. Refusing it by name means the image adapter
/// decodes every submitted block.
#[test]
fn x1_bad_images_are_refused_per_block_and_nothing_runs() {
    let root = temp_dir("bad-images");
    let script = write_script(&root, vec![ScriptedTurn::text("the only scripted turn")]);
    let mut client = Client::scripted(&root, &script, "allow");
    let session = client.handshake();

    // (label, the fault class §16.7 expects to be distinguishable)
    let files: [(&str, &str, &str); 5] = [
        ("truncated.png", "image/png", "decode"),
        ("truncated.jpg", "image/jpeg", "decode"),
        ("mime-lie-png-in.jpg", "image/jpeg", "mime"),
        ("mime-lie-jpeg-in.png", "image/png", "mime"),
        ("not-an-image.png", "image/png", "magic"),
    ];
    let payloads: [(&str, &str, &str); 6] = [
        ("b64-invalid-characters", "@@@ not base64 @@@", "base64"),
        ("b64-impossible-length", "A", "base64"),
        ("b64-padding-in-the-middle", "AA=A", "base64"),
        ("b64-ascii-image", "aW1hZ2U=", "magic"),
        ("b64-empty", "", "empty"),
        // The eight-byte PNG signature and nothing else: the magic check passes, and only a
        // decoder can say so. One character shorter would be an invalid group instead, which
        // is a different fault and would make this case prove nothing.
        ("b64-png-signature-only", "iVBORw0KGgo=", "decode"),
    ];

    // The named reason each case came back with. `unsupported` is this surface's existing
    // field for "refused, and here is what was refused" (`acp.rs:372`), so the assertion
    // stays on the wire that already exists instead of inventing a new one.
    let mut reasons: Vec<(&str, &str, String)> = Vec::new();
    for (name, mime, fault) in files {
        let reply = client.request(
            "session/prompt",
            json!({
                "sessionId": session,
                "prompt": [{"type": "text", "text": "look"}, image_block(name, mime)],
                "_meta": {"submissionId": format!("x1-bad-file-{name}")},
            }),
        );
        let shown = reply["error"]["data"]["unsupported"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            !shown.is_empty(),
            "{name} must be refused with a named reason, not carried and not silently \
             dropped: {reply}"
        );
        reasons.push((name, fault, shown));
    }
    for (label, data, fault) in payloads {
        let reply = client.request(
            "session/prompt",
            json!({
                "sessionId": session,
                "prompt": [{"type": "image", "mimeType": "image/png", "data": data}],
                "_meta": {"submissionId": format!("x1-bad-payload-{label}")},
            }),
        );
        let shown = reply["error"]["data"]["unsupported"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            !shown.is_empty(),
            "{label} must be refused by name, not carried: {reply}"
        );
        reasons.push((label, fault, shown));
    }

    let named = |label: &str| -> String {
        reasons
            .iter()
            .find(|(name, _, _)| *name == label)
            .map(|(_, _, shown)| shown.clone())
            .unwrap_or_else(|| panic!("{label} produced no refusal to name"))
    };
    let distinct: BTreeSet<String> = reasons.iter().map(|(_, _, shown)| shown.clone()).collect();
    assert!(
        distinct.len() >= 3,
        "base64 faults, decode faults and mime faults are different refusals (§16.7); this \
         build answered {} distinct reason(s) for {} cases: {reasons:?}",
        distinct.len(),
        reasons.len()
    );
    // A count is not the requirement: the three classes §16.7 names must be separable, one
    // from the other, by a client reading only the frame.
    let by_base64 = named("b64-invalid-characters");
    let by_decode = named("truncated.png");
    let by_mime = named("mime-lie-png-in.jpg");
    assert_ne!(
        by_base64, by_decode,
        "a picture that is not base64 and a picture that is cut in half are different \
         refusals: {reasons:?}"
    );
    assert_ne!(
        by_base64, by_mime,
        "not base64 and not the declared format are different refusals: {reasons:?}"
    );
    assert_ne!(
        by_decode, by_mime,
        "a truncated picture is not a mislabelled picture: {reasons:?}"
    );

    // Nothing above reached the model: the one scripted turn is still there.
    let good = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": "now a real question"}],
            "_meta": {"submissionId": "x1-after-bad"},
        }),
    );
    assert_eq!(
        good["result"]["stopReason"],
        json!("end_turn"),
        "the good prompt after the refused ones must run: {good}"
    );
    assert!(
        Client::text_of(&client.updates(&session, "agent_message_chunk"))
            .contains("the only scripted turn"),
        "a refused prompt must not consume a scripted turn"
    );

    // And no refused prompt became a user message: one good prompt, one user message.
    let loaded = client.request("session/load", json!({"sessionId": session}));
    assert_eq!(
        loaded["result"]["_meta"]["userMessages"],
        json!(1),
        "{} refused submissions must leave no durable user intent behind: {loaded}",
        reasons.len()
    );
    finish(client, &root);
}

// ---------------------------------------------------------------------------------------
// 5. The endpoint gets the picture's own bytes.
// ---------------------------------------------------------------------------------------

/// §16.7: "复用既有数量/字节/像素预算、缩放及真实 image wire". The "real image wire" half is
/// already green at the loop layer (`tests/provider_image_wire.rs`); what X1 adds is that an
/// **ACP** submission reaches it. So this is the join: an ACP client sends a picture, and the
/// HTTP body the adapter writes must carry `data:image/png;base64,<the fixture's own bytes>`.
/// Not a path in the text, not a placeholder, not a re-encode of the same bytes.
#[test]
fn x1_endpoint_receives_real_image_bytes() {
    let endpoint = Endpoint::start();
    let (marker, reply) = one_turn_with_image(
        &endpoint,
        "endpoint",
        "portrait-512x384.png",
        "image/png",
        Some(CAPS_IMAGE_SUPPORTED),
    );
    assert!(!refused(&reply), "the submission is carried: {reply}");
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");

    let body = endpoint.body_for(&marker).unwrap_or_else(|| {
        panic!(
            "the endpoint saw {} request(s) and none carried {marker:?}; an ACP image \
             submission must reach the wire",
            endpoint.requests()
        )
    });
    assert!(
        body.contains("\"image_url\""),
        "a real multimodal part, not a path in the text: {body}"
    );
    let expected = base64_encode(&fixture_bytes("portrait-512x384.png"));
    assert!(
        body.contains(&format!("data:image/png;base64,{expected}")),
        "the part must carry the fixture's own bytes under the sniffed mime"
    );
}

// ---------------------------------------------------------------------------------------
// 6. The three capability states, and the same accepted submission under each.
// ---------------------------------------------------------------------------------------

/// §16.7: "image=true 表示能接收/保存/传递，不代表模型必看见；模型 supported/unsupported/
/// unknown 三态沿现有媒体链". Accepting is one decision, sending is another, and this test
/// holds them apart: the same prompt is *carried* in all three states, and only the request
/// body differs.
///
/// The two placeholder sentences asserted below are the loop's own (`pet-loop/src/lib.rs:1913`
/// and `:1916`), which is why the assertion is on their words rather than on a number.
#[test]
fn x1_the_three_states_are_sent_differently() {
    let endpoint = Endpoint::start();

    let (supported_marker, supported) = one_turn_with_image(
        &endpoint,
        "state-supported",
        "portrait-512x384.png",
        "image/png",
        Some(CAPS_IMAGE_SUPPORTED),
    );
    let (unsupported_marker, unsupported) = one_turn_with_image(
        &endpoint,
        "state-unsupported",
        "portrait-512x384.png",
        "image/png",
        Some(CAPS_IMAGE_UNSUPPORTED),
    );
    let (unknown_marker, unknown) = one_turn_with_image(
        &endpoint,
        "state-unknown",
        "portrait-512x384.png",
        "image/png",
        None,
    );

    for (label, reply) in [
        ("supported", &supported),
        ("unsupported", &unsupported),
        ("unknown", &unknown),
    ] {
        assert!(
            !refused(reply),
            "imageInput={label}: the gateway accepts and carries the submission either way, \
             and only the model's part differs: {reply}"
        );
        assert_eq!(
            reply["result"]["stopReason"],
            json!("end_turn"),
            "imageInput={label}: {reply}"
        );
    }

    let expected = format!(
        "data:image/png;base64,{}",
        base64_encode(&fixture_bytes("portrait-512x384.png"))
    );

    let supported_body = endpoint
        .body_for(&supported_marker)
        .unwrap_or_else(|| panic!("imageInput=supported made no request"));
    assert!(
        supported_body.contains(&expected),
        "declared present means the picture is on the wire"
    );

    let unsupported_body = endpoint
        .body_for(&unsupported_marker)
        .unwrap_or_else(|| panic!("imageInput=unsupported made no request"));
    assert!(
        !unsupported_body.contains("\"image_url\""),
        "declared absent means no image part at all: {unsupported_body}"
    );
    assert!(
        unsupported_body.contains("the model does not support image input"),
        "and the model is told why, in the loop's own words: {unsupported_body}"
    );

    let unknown_body = endpoint
        .body_for(&unknown_marker)
        .unwrap_or_else(|| panic!("an undeclared imageInput made no request"));
    assert!(
        !unknown_body.contains("\"image_url\""),
        "undeclared is not supported: {unknown_body}"
    );
    assert!(
        unknown_body.contains("the model's image input support is undeclared"),
        "unknown says 'nobody declared', which is not the same sentence as 'cannot': \
         {unknown_body}"
    );
    assert!(
        !unknown_body.contains(&expected),
        "an undeclared model must not be handed the bytes it never agreed to take"
    );
}

// ---------------------------------------------------------------------------------------
// 7. A picture the endpoint would refuse is scaled first, not passed through.
// ---------------------------------------------------------------------------------------

/// §16.7: "4K 有效图走已有缩放". The budget is not a new one — `pet-kernel::media` already
/// scales anything whose longest edge passes 2048 — but a submission that never reaches it
/// proves nothing. So: submit the 3840×2160 fixture, and assert the wire carries *a* PNG that
/// is not the file's own bytes.
///
/// Asserting the wire is not the raw fixture is exactly what "scaled" means here; it is also
/// the assertion that fails if staging quietly forwards the original and relies on the model
/// to cope.
#[test]
fn x1_a_four_k_screenshot_is_scaled_before_it_is_sent() {
    let endpoint = Endpoint::start();
    let (marker, reply) = one_turn_with_image(
        &endpoint,
        "scale",
        "screenshot-3840x2160.png",
        "image/png",
        Some(CAPS_IMAGE_SUPPORTED),
    );
    assert!(!refused(&reply), "the submission is carried: {reply}");
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");

    let body = endpoint
        .body_for(&marker)
        .unwrap_or_else(|| panic!("the endpoint saw {} request(s)", endpoint.requests()));
    let original = base64_encode(&fixture_bytes("screenshot-3840x2160.png"));
    assert!(
        body.contains("data:image/png;base64,"),
        "a 4K PNG is scaled, not dropped: {body}"
    );
    assert!(
        !body.contains(&original),
        "the wire carried the 3840-wide original unchanged; the scale budget was not applied"
    );
}

// ---------------------------------------------------------------------------------------
// 8. The same submission id with a different picture is a conflict, not a replay.
// ---------------------------------------------------------------------------------------

/// §16.7: "相同 submission 不重落盘/不重跑，换图应冲突". The reconnect rule is
/// `acp.rs:511`: a repeated `submissionId` is answered from the in-process record without
/// looking at the payload — which is right for a reconnect and wrong for this case, because
/// answering it from the record tells the user their second picture was seen when it never
/// was.
///
/// The assertion is behavioural, not verbal: a conflict must be *refused* and must be silent
/// on the model. Which of the two existing refusal shapes carries it (an error frame, or a
/// `refusal` stop reason) is left to the implementation, because both already exist here.
#[test]
fn x1_same_submission_with_a_different_image_conflicts() {
    let root = temp_dir("submission");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::text("first answer"),
            ScriptedTurn::text("second answer"),
        ],
    );
    let mut client = Client::scripted(&root, &script, "allow");
    let session = client.handshake();

    let id = "x1-same-submission";
    let first = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [image_block("portrait-512x384.png", "image/png")],
            "_meta": {"submissionId": id},
        }),
    );
    assert!(!refused(&first), "the first submission is carried: {first}");
    assert_eq!(first["result"]["stopReason"], json!("end_turn"), "{first}");

    let repeated = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [image_block("portrait-512x384.png", "image/png")],
            "_meta": {"submissionId": id},
        }),
    );
    assert_eq!(
        repeated["result"]["_meta"]["replayed"],
        json!(true),
        "the same picture under the same id is answered from the record, not re-run: \
         {repeated}"
    );
    assert_eq!(
        repeated["result"]["stopReason"],
        json!("end_turn"),
        "the recorded answer is the answer: {repeated}"
    );

    let different = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [image_block("portrait-512x384.jpg", "image/jpeg")],
            "_meta": {"submissionId": id},
        }),
    );
    assert!(
        refused(&different),
        "a different picture under the same submission id must conflict, not be replayed as \
         if the second picture had been seen: {different}"
    );
    assert!(
        !Client::text_of(&client.updates(&session, "agent_message_chunk"))
            .contains("second answer"),
        "the conflicting submission must not run another turn"
    );

    let loaded = client.request("session/load", json!({"sessionId": session}));
    assert_eq!(
        loaded["result"]["_meta"]["userMessages"],
        json!(1),
        "the refused conflict left no second durable user intent: {loaded}"
    );
    finish(client, &root);
}

// ---------------------------------------------------------------------------------------
// The suite's own fixture: the hand-written encoder is RFC 4648.
// ---------------------------------------------------------------------------------------

/// Green today, and that is its purpose.
///
/// Every wire assertion above compares against `base64_encode`, which was written here rather
/// than imported so the comparison is a check and not a tautology. This test is what keeps
/// that from being a second unknown: the bytes these fixtures encode to must equal what the
/// crate's own encoder says, so a failure in the tests above is about the product.
#[test]
fn x1_the_test_encoder_agrees_with_the_crate() {
    for name in FIXTURES {
        let bytes = fixture_bytes(name);
        assert_eq!(
            base64_encode(&bytes),
            pet_kernel::base64::encode(&bytes),
            "the test's encoder and pet_kernel::base64 disagree about {name}"
        );
    }
    // The RFC's own vectors, so a shared bug in both encoders is still visible.
    assert_eq!(base64_encode(b""), "");
    assert_eq!(base64_encode(b"f"), "Zg==");
    assert_eq!(base64_encode(b"fo"), "Zm8=");
    assert_eq!(base64_encode(b"foo"), "Zm9v");
    assert_eq!(base64_encode(b"foobar"), "Zm9vYmFy");
}
