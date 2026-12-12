//! The OpenAI-compatible request body this build sends, as a frozen golden.
//!
//! D2 adds a second protocol adapter beside this one. The rule that makes the second
//! adapter an *addition* rather than a change is that a deployment which never selects
//! it keeps producing the same bytes: the request body, the header set and the retry
//! decisions are byte-for-byte what they were. A refactor shared between two adapters
//! is exactly where that stops being obvious, so the bytes are pinned here.
//!
//! The golden is not hand-written. It was produced by the *pre-change* adapter
//! (`PET_WRITE_OPENAI_GOLDEN=1` writes it, any other run compares), so it records what
//! the shipped code really sent, not what this file's author believed it sent.
//!
//! What the sample holds, and why each part is in it: a leading system turn, a user turn
//! with a real image part, an assistant turn that reasoned and asked for a tool, the
//! answering tool turn, a second assistant turn, a second user turn, and two tool
//! declarations. Every branch of the encoder is therefore on the wire in one body.

use pet_kernel::ports::{
    ChatMessage, ImagePart, ModelLimits, ProviderRequest, Role, ToolDeclaration, WireToolCall,
};
use pet_providers::openai::{
    request_body_for_test, OpenAiCompatConfig, OpenAiCompatProvider, ReasoningDialect,
};
use serde_json::Value;

/// `1x1` transparent PNG, so the image part carries a real mime and real bytes.
const PNG_BASE64: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8\
BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

fn golden_path() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("fixtures")
        .join("openai_request_golden.json")
}

fn sample() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:golden".to_string(),
        provider_id: "openai-compatible:golden".to_string(),
        model_id: "golden-model".to_string(),
        messages: vec![
            ChatMessage::new(Role::System, "you are a careful coding agent"),
            ChatMessage::new(Role::User, "read the picture and the file").with_images(vec![
                ImagePart {
                    mime: "image/png".to_string(),
                    sha256: "0".repeat(64),
                    source: "workspace/plate.png".to_string(),
                    bytes: 68,
                    data_base64: PNG_BASE64.to_string(),
                },
            ]),
            ChatMessage::new(Role::Assistant, "")
                .with_reasoning("first I look at the file")
                .with_tool_calls(vec![WireToolCall {
                    id: "call_1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"workspace/notes.txt\"}".to_string(),
                }]),
            ChatMessage::new(Role::Tool, "line one").answering("call_1"),
            ChatMessage::new(Role::Assistant, "the file says line one"),
            ChatMessage::new(Role::User, "now summarize it"),
        ],
        tools: vec![
            ToolDeclaration {
                name: "fs.read".to_string(),
                description: "read a file".to_string(),
                parameters: serde_json::json!({
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                }),
            },
            ToolDeclaration {
                name: "doc.read".to_string(),
                description: "read a document".to_string(),
                parameters: serde_json::json!({
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                }),
            },
        ],
        max_tokens: 4096,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

fn provider(dialect: ReasoningDialect) -> OpenAiCompatProvider {
    let limits = ModelLimits {
        context_window: 131_072,
        max_output_tokens: 8_192,
    };
    let mut config = OpenAiCompatConfig::new("https://endpoint.invalid/v1", "golden-model", limits);
    config.reasoning_dialect = dialect;
    OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
}

/// The three shapes the OpenAI adapter can put on the wire: thinking requested, a
/// downgrade spelled the OpenAI way, and a downgrade spelled the DeepSeek way.
fn bodies() -> Vec<(&'static str, Value)> {
    let mut asked = sample();
    asked.reasoning_enabled = true;
    let mut downgraded = sample();
    downgraded.reasoning_enabled = false;
    vec![
        (
            "thinking_requested",
            request_body_for_test(&provider(ReasoningDialect::OpenAiEffort), &asked),
        ),
        (
            "downgraded_openai_effort",
            request_body_for_test(&provider(ReasoningDialect::OpenAiEffort), &downgraded),
        ),
        (
            "downgraded_thinking_type",
            request_body_for_test(&provider(ReasoningDialect::ThinkingType), &downgraded),
        ),
        (
            "downgrade_unsupported_dialect",
            request_body_for_test(&provider(ReasoningDialect::Unsupported), &downgraded),
        ),
    ]
}

#[test]
fn the_openai_request_body_is_byte_identical_to_the_pinned_golden() {
    let produced = serde_json::to_value(
        bodies()
            .into_iter()
            .map(|(name, body)| (name.to_string(), body))
            .collect::<serde_json::Map<String, Value>>(),
    )
    .expect("serialize");
    if std::env::var("PET_WRITE_OPENAI_GOLDEN").is_ok() {
        std::fs::create_dir_all(golden_path().parent().expect("parent")).expect("mkdir");
        std::fs::write(
            golden_path(),
            format!(
                "{}\n",
                serde_json::to_string_pretty(&produced).expect("pretty")
            ),
        )
        .expect("write golden");
        return;
    }
    let text = std::fs::read_to_string(golden_path())
        .expect("the pinned golden is missing: regenerate with PET_WRITE_OPENAI_GOLDEN=1");
    let pinned: Value = serde_json::from_str(&text).expect("golden is JSON");
    assert_eq!(
        produced, pinned,
        "the OpenAI-compatible request body changed. A second protocol adapter must not \
         move a byte of the first one's wire; if this change is intended, it is a wire \
         contract change and needs its own evidence"
    );
}
