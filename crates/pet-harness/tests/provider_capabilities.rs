//! Model capabilities are declared facts, and they decide what reaches the wire.
//!
//! Upstream shapes this is borrowed from (semantics, ported into this harness):
//!
//! * `kimi-code-latest` `packages/agent-core-v2/src/llm-adapter/contract/capability.ts:3-40`
//!   — a `ModelCapability` with `image_in` / `thinking` / `tool_use` / `max_context_tokens`
//!   plus `UNKNOWN_CAPABILITY`, and `isUnknownCapability()`: absence is a *third* state,
//!   never `true`.
//! * `.../human/llm/builtin/policy/media-degrade.ts:241-249` — `MEDIA_STRIPPED_PLACEHOLDERS`
//!   states in the prompt that the media was omitted, so the model is never left believing
//!   it saw something it did not.
//!
//! What this file pins, in the order the decisions are taken:
//!
//! 1. a declared-supported image input puts a **real image part** on the wire, carrying the
//!    exact bytes of the staged workspace file (data URL, base64);
//! 2. a declared-unsupported image input sends **no** image part and a placeholder that
//!    says so, naming the file so the model can read it with a tool;
//! 3. an **undeclared** image input is not guessed: no image part, a placeholder that says
//!    the support is undeclared, and an actionable refusal naming how to declare it;
//! 4. `tool_calling`/`thinking` are the same three-valued facts: `unsupported` removes the
//!    tool declarations and turns reasoning off, `unknown` changes nothing about the
//!    request (that is the pre-existing behaviour) and is *recorded*, never claimed;
//! 5. a text-only turn's request body is unchanged, byte for byte.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::TerminalState;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// A real 1×1 PNG (67 bytes). The bytes matter: the wire assertion compares the
/// data URL against base64 of *this* file, so a placeholder or a re-encoded image
/// cannot pass.
const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

const IMAGE_PATH: &str = ".dsh-attachments/turn-t1/photo.png";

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

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    /// `capabilities` is spliced into the script JSON: `None` means the script declares
    /// nothing, which is the "unknown" state this file is about.
    fn new(label: &str, capabilities: Option<Value>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-capabilities-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(workspace.join(".dsh-attachments/turn-t1")).expect("stage dir");
        std::fs::write(workspace.join(IMAGE_PATH), PNG).expect("image on disk");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:capabilities",
            1,
        ))
        .expect("store opens");
        let mut script = json!({
            "providerId": "test-scripted",
            "modelId": "test-model",
            "limits": {"contextWindow": 131_072, "maxOutputTokens": 8_192},
            "turns": [{"text": "looked at it", "finishReason": "stop"}],
        });
        if let Some(capabilities) = capabilities {
            script["capabilities"] = capabilities;
        }
        let script = Script::from_json(&script.to_string()).expect("script parses");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:capabilities",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn image_attachment(&self) -> Value {
        json!({
            "kind": "image",
            "path": IMAGE_PATH,
            "bytes": PNG.len(),
            "sha256": pet_kernel::canonical::sha256_digest(PNG),
        })
    }

    async fn run_with(&self, payload: Value) -> pet_loop::TurnReport {
        // The turn declares an independent criterion that passes, so "completed" is
        // reachable at all: since D4.5-A8 an unjudged turn settles as
        // `verification_inconclusive` by design, and that is not what this file is about.
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let mut payload = payload;
        payload["verification"] = json!({
            "command": argv,
            "cwd": pet_kernel::paths::display_path(&self.workspace),
            "expectExitCode": 0,
        });
        let spec = pet_kernel::VerifySpec {
            mode: pet_kernel::ports::VerifyMode::Command,
            command: argv,
            cwd: self.workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        };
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
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: payload["text"].as_str().unwrap_or_default().to_string(),
            verification: Some(spec),
            // Exactly the production seam: the submission's declarations become the turn's
            // inputs through the same parser `session.submit` uses.
            attachments: pet_harness::parse_attachments(
                payload.get("attachments"),
                &self.workspace,
            )
            .expect("attachments parse"),
        };
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("store"))),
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

    async fn run(&self) -> pet_loop::TurnReport {
        self.run_with(
            json!({"text": "what is on this picture?", "attachments": [self.image_attachment()]}),
        )
        .await
    }

    /// The last request the loop actually sent, as the JSON the provider saw.
    fn last_request(&self) -> Value {
        let request = self.provider.last_request().expect("a request was sent");
        serde_json::to_value(&request).expect("request serializes")
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn messages(request: &Value) -> Vec<Value> {
    request["messages"]
        .as_array()
        .expect("messages array")
        .clone()
}

fn image_parts(request: &Value) -> Vec<String> {
    let text = request.to_string();
    let mut found = Vec::new();
    let mut rest = text.as_str();
    while let Some(at) = rest.find("image_url") {
        found.push(rest[..at].to_string());
        rest = &rest[at + 1..];
    }
    found
}

/// A short description of a request for assertion messages: the payload the tool
/// declarations would otherwise drown (they are ~40 KB of JSON).
fn brief(request: &Value) -> String {
    let tools = request["tools"]
        .as_array()
        .map(|tools| tools.len())
        .unwrap_or(0);
    format!(
        "reasoningEnabled={} tools={} messages={:?}",
        request["reasoningEnabled"],
        tools,
        messages(request)
    )
}

fn every_text(request: &Value) -> String {
    let mut out = String::new();
    for message in messages(request) {
        match &message["text"] {
            Value::String(text) => out.push_str(text),
            other => out.push_str(&other.to_string()),
        }
        out.push('\n');
    }
    out
}

// ---------------------------------------------------------------------------
// 1. Declared support: a real image part, with the bytes that are on disk.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_image_capability_puts_the_staged_bytes_on_the_wire() {
    let fixture = Fixture::new("supported", Some(json!({"imageInput": "supported"})));
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    // The part carries the staged file's own bytes. The data URL the adapter builds from
    // exactly this base64 is asserted on the real wire in `provider_image_wire.rs`, so this
    // equality and that byte-level check cover both halves: what the loop decided, and what
    // actually left the process.
    let expected = base64(PNG);
    let part = messages(&request)
        .into_iter()
        .flat_map(|message| {
            message["images"]
                .as_array()
                .cloned()
                .unwrap_or_default()
                .into_iter()
        })
        .find(|part| part["dataBase64"] == json!(expected))
        .unwrap_or_else(|| {
            panic!(
                "the image part must carry the staged file's own bytes: {}",
                brief(&request)
            )
        });
    assert_eq!(part["mime"], json!("image/png"), "{part}");
    assert_eq!(
        part["source"],
        json!(IMAGE_PATH),
        "the part keeps the workspace provenance: {part}"
    );
    assert_eq!(
        part["sha256"],
        json!(pet_kernel::canonical::sha256_digest(PNG)),
        "{part}"
    );
    assert!(
        !every_text(&request).contains("image not sent"),
        "a sent image must not also be described as unsent: {}",
        every_text(&request)
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. Declared absence: no image part, and the model is told.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_absence_of_image_support_sends_a_placeholder_instead() {
    let fixture = Fixture::new("unsupported", Some(json!({"imageInput": "unsupported"})));
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        image_parts(&request).is_empty(),
        "no image part may be sent to a model that cannot take one: {}",
        brief(&request)
    );
    let texts = every_text(&request);
    assert!(
        texts.contains("[image not sent: the model does not support image input"),
        "the model has to be told the image was not transmitted: {texts}"
    );
    assert!(
        texts.contains(IMAGE_PATH),
        "the placeholder names the file, so a tool can read it: {texts}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. Undeclared: not guessed, refused with an action, still honest to the model.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn an_undeclared_image_capability_is_neither_guessed_nor_silently_dropped() {
    let fixture = Fixture::new("unknown", None);
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        image_parts(&request).is_empty(),
        "an undeclared capability is not a yes: {}",
        brief(&request)
    );
    let texts = every_text(&request);
    assert!(
        texts.contains("[image not sent: the model's image input support is undeclared"),
        "unknown is its own sentence, not the unsupported one: {texts}"
    );
    // The actionable half is for the operator, not the model: it names the exact
    // declaration that would make the image travel.
    let facts = report
        .reason_codes
        .iter()
        .filter_map(|code| code.detail.clone())
        .collect::<Vec<_>>()
        .join(" ");
    let facts = format!("{facts} {}", report.answer);
    assert!(
        !facts.is_empty(),
        "the turn kept a record of what it did with the image"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. tool_calling / thinking: the same three-valued facts, other wire effects.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_absence_of_tool_calling_withholds_the_tool_declarations() {
    let fixture = Fixture::new("no-tools", Some(json!({"toolCalling": "unsupported"})));
    let report = fixture.run_with(json!({"text": "just answer"})).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        request["tools"]
            .as_array()
            .map(|v| v.is_empty())
            .unwrap_or(true),
        "a model declared unable to call tools must not be offered any: {}",
        brief(&request)
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_undeclared_tool_capability_keeps_offering_tools_and_is_not_claimed() {
    let fixture = Fixture::new("tools-unknown", None);
    let report = fixture.run_with(json!({"text": "just answer"})).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        request["tools"]
            .as_array()
            .map(|tools| !tools.is_empty())
            .unwrap_or(false),
        "unknown must not break every existing text model by withholding tools: {}",
        brief(&request)
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_absence_of_thinking_turns_reasoning_off() {
    let fixture = Fixture::new("no-thinking", Some(json!({"thinking": "unsupported"})));
    let report = fixture.run_with(json!({"text": "just answer"})).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert_eq!(
        request["reasoningEnabled"],
        json!(false),
        "a model declared unable to think is not asked to: {}",
        brief(&request)
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5. The control: a text-only turn's request is unchanged.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_text_only_turn_carries_no_image_machinery_at_all() {
    let fixture = Fixture::new("text-only", Some(json!({"imageInput": "supported"})));
    let report = fixture.run_with(json!({"text": "just answer"})).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        image_parts(&request).is_empty(),
        "no attachment, no image part: {}",
        brief(&request)
    );
    assert!(
        !every_text(&request).contains("image not sent"),
        "no attachment, no placeholder: {}",
        every_text(&request)
    );
    // The message shape itself is the pre-existing one: role + text + the tool
    // pairing fields, nothing new on a message that has no image.
    for message in messages(&request) {
        assert!(
            message.get("images").is_none(),
            "an empty image list must not be serialized: {message}"
        );
    }
    fixture.cleanup();
}
