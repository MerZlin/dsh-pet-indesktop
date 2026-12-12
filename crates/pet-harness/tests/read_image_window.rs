//! A picture read through a **window** still reaches the request as a picture (W8/P3).
//!
//! The defect this file pins is a silent downgrade, so the assertions are about the two
//! things the model can end up with: a real image part, or a sentence that says the image
//! was not sent. What must never happen is a third outcome — the model receiving PNG bytes
//! as text with no image and no statement, which is why a real run had the model write its
//! own PNG decoder (T07-S1/S3) and why the undeclared-capability sample got no downgrade
//! notice at all (T07-U1).
//!
//! The read is `fs.read {"lineCount": 1}` on a 1057-byte PNG: a perfectly reasonable request
//! from a model protecting its context, and — before the fix — exactly the request that made
//! the picture disappear.
//!
//! This is the loop's decision, read off the request the provider was actually handed. The
//! byte-level half (a data URL of these very bytes on a real socket) is
//! `provider_image_wire.rs`; the tool's own answer is asserted in `pet-tools`.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// A real 32×32 PNG, 1057 bytes — bigger than the window below, so the window is partial.
const PLATE_PNG_HEX: &str = concat!(
    "89504e470d0a1a0a0000000d4948445200000020000000200802000000fc18eda3000003e849444154789cadd685",
    "5255510085e18d80b4344848374a085212d28d84944183744ba774374a282a2ddd12d2a594744819b4a020208df7",
    "05eecc9933f715d6fcdfcc020000741cc2ab24743834b7f059c4096fa992083d2497b2b9aee445a31541f7309dd1",
    "3c9fc5be96fd591757c0d8ad886f7c897f04322e85de5d132db9215e7b53eae35d995e15f91143a5196bd56f9e1a",
    "9be15a7fd31e9ce5e963d63cbcd6f98472147ccbb5fc59eabe5617b2d99abcddf7f6cf97cabfb36d87df878fb716",
    "cef67f5d9e9f5eb98a8b4948857d9d038f51f81a9702b1802e99b805a5bc1bb5c6f31bfa490c266f986d2ad85c5b",
    "397d876e86cef3c66ddd4e3fb99383235274fd6e15bb649310e854f8dc737fb6df607dc0f4dfb0edd55137f2093f",
    "96e93081b9789985175acb6f4c7e143bad56076c34c7fdeacefe3d54b237d574b0f4e9687de67477ede2e4100d1d",
    "13039f0c8b9c1997ee3601bb34119f26a9a831858c2395aa3fed8358fa2759207783b7604fb2f854bd14e3710581",
    "5d35854f1d7dd4078e97cdfc85ad62f51db23ddd6a137dba3f3e1bed0d3d45fbe24c34ee4d3ff59c673646623e55",
    "6de9d5a3ef05b62b15deeb1f22b73a5eec7c2ed81dafdb9feffeb7327eb2f3fdfcdf2e627f101a9b1a91961bfdba",
    "3aaeb023b1f24b4ae3527ae74ec6c079f6047ece02cdbb55aefcdfa245474a2568fae5b85655a4cf6a69431b5853",
    "9a78de7d14ae6abfd7dea53cd2abbdf8e9d1f6a0c5d98803de9807f56420e74ca4c8d724c5c54c3dc4fec092f7d8",
    "5a04db4e9ad25185cd45e78efb63394f4b1d1f47337f4f97a0a0a090a884f0e4d7515965b1792d096503c9f57369",
    "6d1b2ffb8fb246b15ecf51bcfdc19af74bb0f040f6fd85761996692591730d55603d537c23f7ab16c1d2368966c4",
    "fe4061cc48f9ab83da4fbffbdb31da8799ba97c506d81f1e11f719514f9932af58dcdc7f7a07dd5692c44191d159",
    "93cfcd50cac34cc3dbee899fbb7da0bfeff3f0e8b0848cc89745316f1be2dff726d54ca6b6fc7cd1f33773f8caab",
    "69e237cb0c88fd01ecfe4c1896cd397f5bddbeb0b94b602f47eba4ceedaa27f6cc58d9cbdac0d7e569808f477048",
    "18627f00bb3fe92e79b9c1078a93e62a8baeea6bc19a7f12758e73f4ae941be27d7c4c36687ce3ab19db26627f00",
    "bb3f26abf7ac4e8d1c5efddcc1d33cd1abfc290782d918c2f9a462e54c120dfcf7daefc97eba8fd81fc0ee0fa27f",
    "00bb3f88fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88",
    "fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88fe01aafe0f32ff0055ff07997f80aaff83cc3f40d5ff41e61f",
    "a0eaff20f30f50f57f90f907a8fa3fc8fc0354fd1f64feff038e88ff4c8181700e0000000049454e44ae426082",
);

fn plate_png() -> Vec<u8> {
    (0..PLATE_PNG_HEX.len() / 2)
        .map(|index| u8::from_str_radix(&PLATE_PNG_HEX[index * 2..index * 2 + 2], 16).expect("hex"))
        .collect()
}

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
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

impl Fixture {
    /// The model's own request shape: read the picture with a window, then answer.
    fn new(label: &str, image_input: &str) -> Fixture {
        Self::scenario(label, image_input, |workspace| {
            std::fs::write(workspace.join("plate.png"), plate_png()).expect("picture on disk");
            json!([
                {"toolCalls": [{"name": "fs.read",
                                "arguments": {"path": "plate.png", "lineCount": 1}}],
                 "finishReason": "tool_use"},
                {"text": "读到了。", "finishReason": "stop"},
            ])
        })
    }

    fn scenario(
        label: &str,
        image_input: &str,
        turns: impl FnOnce(&std::path::Path) -> Value,
    ) -> Self {
        let root = std::env::temp_dir().join(format!(
            "pet-read-image-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let turns = turns(&workspace);
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:read-image",
            1,
        ))
        .expect("store opens");
        let script = Script::from_json(
            &json!({
                "providerId": "test-scripted",
                "modelId": "test-model",
                "limits": {"contextWindow": 131_072, "maxOutputTokens": 8_192},
                "capabilities": {"imageInput": image_input},
                "turns": turns,
            })
            .to_string(),
        )
        .expect("script parses");
        Self::with_script(root, workspace, store, script)
    }

    fn with_script(root: PathBuf, workspace: PathBuf, store: Store, script: Script) -> Self {
        Fixture {
            root,
            workspace,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:read-image",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    async fn run(&self) -> pet_loop::TurnReport {
        // An independent criterion that passes, so the terminal state says nothing about
        // verification and everything about whether the turn ran.
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let payload = json!({
            "text": "读一下工作区里的 plate.png，然后告诉我它是什么。",
            "verification": {
                "command": argv,
                "cwd": pet_kernel::paths::display_path(&self.workspace),
                "expectExitCode": 0,
            },
        });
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
            verification: Some(pet_kernel::VerifySpec {
                mode: pet_kernel::ports::VerifyMode::Command,
                command: argv,
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
            attachments: Vec::new(),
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

    /// The request the loop sent **after** the tool answered — the one that has to carry the
    /// picture.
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

fn image_parts(request: &Value) -> Vec<Value> {
    messages(request)
        .into_iter()
        .flat_map(|message| {
            message["images"]
                .as_array()
                .cloned()
                .unwrap_or_default()
                .into_iter()
        })
        .collect()
}

// ---------------------------------------------------------------------------
// 1. The model declared that it takes pictures: the window must not lose it.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_window_over_a_picture_reaches_the_request_as_an_image_part() {
    let fixture = Fixture::new("supported", "supported");
    let png = plate_png();
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "one request for the read, one for the answer"
    );
    let request = fixture.last_request();
    let parts = image_parts(&request);
    assert_eq!(
        parts.len(),
        1,
        "the request after a picture read carries one image part, not PNG bytes as text: {}",
        every_text(&request)
    );
    assert_eq!(
        parts[0]["dataBase64"],
        json!(base64(&png)),
        "and it carries the file's own bytes, all {0} of them (the model asked for one line): {1}",
        png.len(),
        parts[0]
    );
    assert_eq!(parts[0]["mime"], json!("image/png"), "{}", parts[0]);
    assert_eq!(
        parts[0]["sha256"],
        json!(pet_kernel::canonical::sha256_digest(&png)),
        "{}",
        parts[0]
    );
    assert!(
        !every_text(&request).contains("image not sent"),
        "a picture that did travel must not also be described as unsent: {}",
        every_text(&request)
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. The model declared that it does not: the downgrade must be *stated*.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_window_over_a_picture_to_a_text_only_model_is_reported_as_not_sent() {
    let fixture = Fixture::new("unsupported", "unsupported");
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        image_parts(&request).is_empty(),
        "a model that cannot take a picture must not be sent one: {}",
        every_text(&request)
    );
    let texts = every_text(&request);
    assert!(
        texts.contains("[image not sent: the model does not support image input"),
        "the model has to be told the picture it read was not transmitted — silence here is \
         how T07-U1 lost the downgrade notice: {texts}"
    );
    assert!(
        texts.contains("plate.png"),
        "the placeholder names the file, so the model can act on it: {texts}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. Undeclared support: still its own sentence, never the binary window.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_window_over_a_picture_with_no_declaration_says_the_support_is_undeclared() {
    let fixture = Fixture::new("unknown", "unknown");
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let request = fixture.last_request();
    assert!(
        image_parts(&request).is_empty(),
        "an undeclared capability is not a yes: {}",
        every_text(&request)
    );
    let texts = every_text(&request);
    assert!(
        texts.contains("[image not sent: the model's image input support is undeclared"),
        "unknown is its own sentence: {texts}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn continuing_a_text_read_keeps_both_pages_in_the_model_request() {
    let fixture = Fixture::scenario("text-pages", "unsupported", |workspace| {
        use pet_kernel::ports::{Tool, ToolContext};
        let path = workspace.join("pages.txt");
        let text: String = (1..=500)
            .map(|line| format!("page-row-{line:03}: {}\n", "x".repeat(80)))
            .collect();
        std::fs::write(&path, text).unwrap();
        let arguments = json!({"path": path, "startLine": 1});
        let tool = pet_tools::FsRead::default();
        let ctx = ToolContext {
            identity: Identity::new("p", "i", 1, "b", "s", "br").with_operation("probe"),
            workspace_root: workspace.to_path_buf(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool.prepare(&arguments, &ctx).unwrap();
        // Resolve the real cursor so the fixture does not encode a particular page size.
        let first = tokio::task::block_in_place(|| {
            tokio::runtime::Handle::current().block_on(tool.execute(
                &prepared,
                ctx,
                CancelToken::new(),
            ))
        });
        let details = first.details.unwrap();
        let cursor = details["nextStartLine"]
            .as_u64()
            .expect("second page exists");
        assert_eq!(cursor, details["endLine"].as_u64().unwrap() + 1);
        json!([
            {"toolCalls": [{"name": "fs.read", "arguments": arguments}], "finishReason": "tool_use"},
            {"toolCalls": [{"name": "fs.read", "arguments": {"path": path, "startLine": cursor}}], "finishReason": "tool_use"},
            {"text": "Read both pages.", "finishReason": "stop"},
        ])
    });
    let cursor = fixture.provider.script().turns[1].tool_calls[0].arguments["startLine"]
        .as_u64()
        .unwrap();
    fixture.run().await;
    assert_eq!(fixture.provider.call_count(), 3);
    let request = fixture.last_request();
    let pages: Vec<_> = messages(&request)
        .into_iter()
        .filter(|message| message["role"] == "tool")
        .collect();
    fixture.cleanup();
    assert_eq!(pages.len(), 2);
    let first = pages[0]["text"].as_str().unwrap();
    let second = pages[1]["text"].as_str().unwrap();
    assert!(
        first.contains("page-row-001:"),
        "first page sent to the model: {first}"
    );
    assert!(second.contains(&format!("page-row-{cursor:03}:")));
    assert!(!first.contains("output was replaced"));
}
