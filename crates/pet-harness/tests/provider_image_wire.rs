//! The image **bytes** that leave this process, over a real socket (D4.5-A9).
//!
//! `provider_capabilities.rs` pins what the loop decides (a real image part with the staged
//! file's own base64, or an explicit placeholder). This file pins the other half: the HTTP
//! body the adapter actually writes, captured byte for byte by a loopback endpoint — the same
//! technique `loop_stream_termination.rs` uses for the stream, applied to the request.
//!
//! Three facts:
//!
//! 1. declared image input ⇒ the request body carries `"type":"image_url"` with
//!    `data:image/png;base64,<the file's bytes>`, i.e. a real multimodal part, not a path in
//!    the text;
//! 2. declared absence ⇒ no image part at all in the bytes, and a text placeholder that says
//!    the image was not transmitted;
//! 3. the mime in the data URL comes from the file's magic bytes, so a `.png` that holds a
//!    JPEG is sent as a JPEG — and a file that is not an image at all is refused by name.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::TerminalState;
use pet_kernel::ports::{CapabilityState, ModelCapabilities, ModelLimits, PermissionMode};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{Store, StoreOptions};

/// A real 1×1 PNG. The bytes are the assertion: the data URL must carry exactly these.
const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

/// The first three bytes of a JFIF JPEG. Enough for the magic-byte decision, which is the
/// only thing this file asks of the format.
const JPEG_HEAD: &[u8] = &[0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, b'J', b'F', b'I', b'F'];

const IMAGE_PATH: &str = ".dsh-attachments/turn-t1/photo.png";

/// Independent base64 encoder: the production one lives in `pet_kernel::base64`, and a test
/// that reused it would only prove the function is self-consistent.
fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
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

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
    seen: Arc<AtomicUsize>,
}

impl Endpoint {
    async fn start() -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::new(AtomicUsize::new(0));
        let recorded = Arc::clone(&bodies);
        let counter = Arc::clone(&seen);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    recorded.lock().expect("bodies").push(body);
                    let chunk = json!({
                        "id": "chatcmpl-img",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {"role": "assistant",
                                     "content": "I looked at it."}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
                    });
                    let payload = format!("data: {chunk}\n\ndata: [DONE]\n\n");
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                        payload.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            bodies,
            seen,
        }
    }

    fn last_body(&self) -> String {
        self.bodies
            .lock()
            .expect("bodies")
            .last()
            .cloned()
            .unwrap_or_default()
    }

    fn requests(&self) -> usize {
        self.seen.load(Ordering::SeqCst)
    }

    fn provider(&self, capabilities: ModelCapabilities) -> Arc<OpenAiCompatProvider> {
        let config = OpenAiCompatConfig::new(
            &self.base_url,
            "loopback-model",
            ModelLimits::declared(131_072, 8_192).expect("limits"),
        )
        .with_capabilities(capabilities);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8_192];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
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

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    endpoint: Endpoint,
    identity: Identity,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    async fn new(label: &str, file: &str, bytes: &[u8]) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-image-wire-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(workspace.join(".dsh-attachments/turn-t1")).expect("stage dir");
        std::fs::write(workspace.join(file), bytes).expect("image on disk");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:image-wire",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            workspace,
            store,
            endpoint: Endpoint::start().await,
            identity: Identity::new(
                "profile:test",
                "instance:image-wire",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    async fn run(&self, capabilities: ModelCapabilities, path: &str, bytes: usize) -> TurnReport {
        let payload = json!({
            "text": "what is on this picture?",
            "attachments": [{
                "kind": "image",
                "path": path,
                "bytes": bytes,
            }],
            "verification": {
                "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) } else { json!(["sh", "-c", "exit 0"]) },
                "cwd": display(&self.workspace),
                "expectExitCode": 0,
            },
        });
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "what is on this picture?".to_string(),
            verification: Some(VerifySpec {
                mode: VerifyMode::Command,
                command: argv,
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
            attachments: pet_harness::parse_attachments(
                payload.get("attachments"),
                &self.workspace,
            )
            .expect("attachments parse"),
        };
        let config = LoopConfig {
            provider_id: "loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        let provider = self.endpoint.provider(capabilities);
        let runner = TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn capabilities(image_input: CapabilityState) -> ModelCapabilities {
    ModelCapabilities::declared(
        ModelLimits::declared(131_072, 8_192).expect("limits"),
        image_input,
        CapabilityState::Unknown,
        CapabilityState::Unknown,
    )
}

// ---------------------------------------------------------------------------
// 1. Declared support: the real data URL, on the real wire.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_multi_modal_model_receives_the_image_bytes_on_the_wire() {
    let fixture = Fixture::new("supported", IMAGE_PATH, PNG).await;
    let report = fixture
        .run(
            capabilities(CapabilityState::Supported),
            IMAGE_PATH,
            PNG.len(),
        )
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let body = fixture.endpoint.last_body();
    let expected = format!("data:image/png;base64,{}", base64(PNG));
    assert!(
        body.contains(&expected),
        "the wire must carry the file's own bytes as a data URL; body was {} bytes",
        body.len()
    );
    assert!(
        body.contains("\"type\":\"image_url\""),
        "the part is an image part: {}",
        &body[..body.len().min(400)]
    );
    let parsed: Value = serde_json::from_str(&body).expect("the body is JSON");
    let messages = parsed["messages"].as_array().expect("messages");
    let message = messages
        .iter()
        .find(|message| message["role"] == "user")
        .expect("the user message")
        .clone();
    let parts = message["content"].as_array().expect("array content");
    assert_eq!(parts[0]["type"], json!("text"), "{parts:?}");
    assert_eq!(
        parts[0]["text"],
        json!("what is on this picture?"),
        "the first user message is the person's own ask, not the live context block"
    );
    assert_eq!(parts[1]["type"], json!("image_url"), "{parts:?}");
    // The live block this turn carries is delivered as non-privileged user background state:
    // it must not enter the system slot and must not merge into the person's ask.
    assert!(
        messages
            .iter()
            .filter(|message| message["role"] == "system")
            .all(|message| {
                !message["content"]
                    .as_str()
                    .is_some_and(|text| text.contains("[live context]"))
            }),
        "a live block is never system content: {messages:?}"
    );
    let live_background: Vec<_> = messages
        .iter()
        .filter(|message| {
            message["role"] == "user"
                && message["content"]
                    .as_str()
                    .is_some_and(|text| text.contains("[live context]"))
        })
        .collect();
    assert_eq!(
        live_background.len(),
        1,
        "the block still reaches the model exactly once, as user background state: {messages:?}"
    );
    assert!(
        live_background[0]["content"]
            .as_str()
            .is_some_and(|text| text.starts_with(pet_context::LIVE_BACKGROUND_NOTE)),
        "the live block carries the background-state framing: {messages:?}"
    );
    let criterion = if cfg!(windows) {
        "command: cmd /c exit 0"
    } else {
        "command: sh -c exit 0"
    };
    assert!(
        body.contains(criterion),
        "the acceptance criterion is delivered verbatim: {}",
        &body[..body.len().min(400)]
    );
    assert_eq!(fixture.endpoint.requests(), 1, "one request");
    assert_eq!(report.images.len(), 1, "{report:?}");
    assert!(report.images[0].sent, "{:?}", report.images);
    assert_eq!(report.images[0].mime, "image/png");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. Declared absence: no image bytes anywhere in the request.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_text_only_model_never_receives_image_bytes() {
    let fixture = Fixture::new("unsupported", IMAGE_PATH, PNG).await;
    let report = fixture
        .run(
            capabilities(CapabilityState::Unsupported),
            IMAGE_PATH,
            PNG.len(),
        )
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let body = fixture.endpoint.last_body();
    assert!(
        !body.contains("image_url"),
        "not one image part may be sent to a text-only model"
    );
    assert!(
        !body.contains(&base64(PNG)),
        "the image bytes must not appear anywhere in the request"
    );
    assert!(
        body.contains("image not sent: the model does not support image input"),
        "the model is told the image was not transmitted"
    );
    assert!(
        !report.images[0].sent,
        "the record says it was not sent: {:?}",
        report.images
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. The format is the file's, not the name's.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_jpeg_named_png_is_sent_as_a_jpeg() {
    let path = ".dsh-attachments/turn-t1/photo.png";
    let fixture = Fixture::new("jpeg-in-png", path, JPEG_HEAD).await;
    let report = fixture
        .run(
            capabilities(CapabilityState::Supported),
            path,
            JPEG_HEAD.len(),
        )
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let body = fixture.endpoint.last_body();
    assert!(
        body.contains(&format!("data:image/jpeg;base64,{}", base64(JPEG_HEAD))),
        "the mime comes from the bytes, so a `.png` holding a JPEG is sent as a JPEG"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. Something that is not an image is refused by name, never sent.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_file_that_is_not_an_image_is_refused_by_name_and_not_sent() {
    let path = ".dsh-attachments/turn-t1/notes.png";
    let text = b"this is a text file with a picture's name";
    let fixture = Fixture::new("not-an-image", path, text).await;
    let report = fixture
        .run(capabilities(CapabilityState::Supported), path, text.len())
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let body = fixture.endpoint.last_body();
    assert!(
        !body.contains("image_url"),
        "a file that is not an image must not be sent as one"
    );
    assert!(
        body.contains("could not be read as an image"),
        "the model is told, by name: {}",
        &body[..body.len().min(600)]
    );
    assert!(!report.images[0].sent, "{:?}", report.images);
    assert!(
        report.images[0]
            .reason
            .contains("not a PNG, JPEG, GIF or WebP"),
        "{:?}",
        report.images
    );
    fixture.cleanup();
}
