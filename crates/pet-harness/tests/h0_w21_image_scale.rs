//! W21 / IMG-SCALE: the two paths that put a picture on the wire must send *the same copy*.
//!
//! A picture reaches a vision endpoint by two routes: `fs.read` hands the loop a media fact,
//! and a submitted attachment is read off the workspace by the loop itself. The audit's
//! 3-06 row names the failure mode exactly — a budget enforced on one route is not a budget,
//! it is a way around it — so the contract this file locks down is not "both scale" but
//! "both scale to the same bytes", which is only true if both call one function.
//!
//! Everything here is measured from the request bodies the loop actually sent: the image part
//! a provider would receive, byte for byte.

use std::path::PathBuf;
use std::sync::Arc;

use pet_kernel::ports::{PermissionMode, VerifyMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

/// How a picture is put in front of the model.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Route {
    /// The model calls `fs.read` on the file; the tool produces the media fact.
    ToolRead,
    /// The submission declares the file as an attachment; the loop reads it.
    Attachment,
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    route: Route,
    picture: Vec<u8>,
}

impl Fixture {
    fn new(label: &str, route: Route, picture: &[u8]) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-image-scale-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("shot.png"), picture).expect("picture on disk");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:image-scale",
            1,
        ))
        .expect("store opens");
        // The model's own shape: read the picture, then answer — or, on the attachment route,
        // just answer, because the picture is already in the first request.
        let turns = match route {
            Route::ToolRead => json!([
                {"toolCalls": [{"name": "fs.read", "arguments": {"path": "shot.png"}}],
                 "finishReason": "tool_use"},
                {"text": "看到了。", "finishReason": "stop"},
            ]),
            Route::Attachment => json!([{"text": "看到了。", "finishReason": "stop"}]),
        };
        let script = Script::from_json(
            &json!({
                "providerId": "test-scripted",
                "modelId": "test-model",
                "limits": {"contextWindow": 131_072, "maxOutputTokens": 8_192},
                "capabilities": {"imageInput": "supported"},
                "turns": turns,
            })
            .to_string(),
        )
        .expect("script parses");
        Fixture {
            root,
            workspace,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:image-scale",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            route,
            picture: picture.to_vec(),
        }
    }

    async fn run(&self) -> TurnReport {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let mut payload = json!({
            "text": "看一下这张图。",
            "verification": {
                "command": argv,
                "cwd": pet_kernel::paths::display_path(&self.workspace),
                "expectExitCode": 0,
            },
        });
        if self.route == Route::Attachment {
            payload["attachments"] = json!([{
                "kind": "image",
                "path": "shot.png",
                "bytes": self.picture.len() as u64,
            }]);
        }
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
            content: "看一下这张图。".to_string(),
            verification: Some(pet_kernel::VerifySpec {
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

    /// The last request the loop sent, as JSON.
    fn last_request(&self) -> Value {
        let request = self.provider.last_request().expect("a request was sent");
        serde_json::to_value(&request).expect("request serializes")
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// Every image part in a request, in message order.
fn image_parts(request: &Value) -> Vec<Value> {
    request["messages"]
        .as_array()
        .cloned()
        .unwrap_or_default()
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

fn every_text(request: &Value) -> String {
    let mut out = String::new();
    for message in request["messages"].as_array().cloned().unwrap_or_default() {
        match &message["text"] {
            Value::String(text) => out.push_str(text),
            other => out.push_str(&other.to_string()),
        }
        out.push('\n');
    }
    out
}

/// A real `width`×`height` PNG: bytes a decoder actually decodes, and a bank of colour that
/// changes down the page so the file is a real screenshot's size class rather than a flat fill.
fn real_png(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::png::{CompressionType, FilterType, PngEncoder};
    use image::ImageEncoder;
    let mut image = image::RgbImage::new(width, height);
    for (x, y, pixel) in image.enumerate_pixels_mut() {
        let band = ((y / 61) ^ (x / 512)) as u8;
        *pixel = image::Rgb([
            band.wrapping_mul(37),
            ((y % 251) as u8).wrapping_add(band),
            (x % 256) as u8 ^ band,
        ]);
    }
    let dynamic = image::DynamicImage::ImageRgb8(image);
    let mut encoded = Vec::new();
    PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
        .write_image(
            dynamic.as_bytes(),
            dynamic.width(),
            dynamic.height(),
            dynamic.color().into(),
        )
        .expect("encode fixture");
    encoded
}

/// Base64 back to bytes, so the copy can be measured as bytes rather than trusted as text.
fn from_base64(text: &str) -> Vec<u8> {
    let mut out = Vec::with_capacity(text.len() / 4 * 3);
    let mut accumulator = 0u32;
    let mut bits = 0u32;
    for byte in text.bytes() {
        let value = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => continue,
        };
        accumulator = (accumulator << 6) | u32::from(value);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((accumulator >> bits) as u8);
            accumulator &= (1 << bits) - 1;
        }
    }
    out
}

// ---------------------------------------------------------------------------
// 1. One function, two routes: the bytes on the wire are identical.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_read_picture_and_a_submitted_picture_arrive_as_the_same_copy() {
    // 2400×900: over the 2048 edge budget, decodable, and small enough that this test is not
    // a load test. The size that matters to the contract is "over the edge", not "huge".
    let png = real_png(2400, 900);
    assert!(
        png.len() as u64 <= pet_kernel::media::MAX_PICTURE_BYTES,
        "the fixture is under the file ceiling: {} byte(s)",
        png.len()
    );

    let read = Fixture::new("read", Route::ToolRead, &png);
    let read_report = read.run().await;
    assert_eq!(
        read_report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "{:?}",
        read_report.reason_codes
    );
    let read_parts = image_parts(&read.last_request());
    assert_eq!(
        read_parts.len(),
        1,
        "the read picture travels: {}",
        every_text(&read.last_request())
    );
    read.cleanup();

    let submitted = Fixture::new("submitted", Route::Attachment, &png);
    let submitted_report = submitted.run().await;
    assert_eq!(
        submitted_report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "{:?}",
        submitted_report.reason_codes
    );
    let submitted_parts = image_parts(&submitted.last_request());
    assert_eq!(
        submitted_parts.len(),
        1,
        "the submitted picture travels: {}",
        every_text(&submitted.last_request())
    );

    // The same copy: not merely "both scaled", but the same bytes, type and digest. Anything
    // else means the two routes decided separately, which is what 3-06 warned about.
    assert_eq!(
        read_parts[0]["dataBase64"], submitted_parts[0]["dataBase64"],
        "the two routes sent different copies of the same file"
    );
    assert_eq!(read_parts[0]["mime"], submitted_parts[0]["mime"]);
    assert_eq!(read_parts[0]["sha256"], submitted_parts[0]["sha256"]);
    assert_ne!(
        read_parts[0]["sha256"],
        json!(pet_kernel::canonical::sha256_digest(&png)),
        "a scaled copy is not the file"
    );

    // And the copy really is within the budget, measured from its own header.
    let sent = from_base64(
        read_parts[0]["dataBase64"]
            .as_str()
            .expect("the part carries bytes"),
    );
    let (width, height) =
        pet_kernel::media::image_dimensions(&sent).expect("the copy is still an image");
    assert!(
        width <= pet_kernel::media::MAX_IMAGE_EDGE && height <= pet_kernel::media::MAX_IMAGE_EDGE,
        "the copy is {width}×{height}, past the {} edge budget",
        pet_kernel::media::MAX_IMAGE_EDGE
    );

    // The turn's own record says what the copy was, on the route that keeps a record of it.
    let report = &submitted_report.images;
    assert_eq!(report.len(), 1, "one declared attachment: {report:?}");
    let record = report[0]
        .reencode
        .as_ref()
        .expect("a scaled attachment is recorded as a re-encode");
    assert_eq!(record.source_width, 2400);
    assert_eq!(record.source_height, 900);
    assert_eq!(record.sent_width, width);
    assert_eq!(record.sent_height, height);
    assert_eq!(
        record.source_sha256,
        pet_kernel::canonical::sha256_digest(&png)
    );
    submitted.cleanup();
}

// ---------------------------------------------------------------------------
// 2. A picture inside every budget is not re-encoded on either route.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_picture_inside_every_budget_travels_untouched_on_both_routes() {
    let png = real_png(640, 480);
    let digest = pet_kernel::canonical::sha256_digest(&png);

    let read = Fixture::new("read-small", Route::ToolRead, &png);
    read.run().await;
    let read_parts = image_parts(&read.last_request());
    assert_eq!(read_parts.len(), 1);
    assert_eq!(
        from_base64(read_parts[0]["dataBase64"].as_str().expect("bytes")),
        png,
        "a picture inside every budget is the file's own bytes"
    );
    read.cleanup();

    let submitted = Fixture::new("submitted-small", Route::Attachment, &png);
    let report = submitted.run().await;
    let submitted_parts = image_parts(&submitted.last_request());
    assert_eq!(
        submitted_parts[0]["dataBase64"],
        read_parts[0]["dataBase64"]
    );
    assert_eq!(submitted_parts[0]["sha256"], json!(digest));
    assert!(
        report.images[0].reencode.is_none(),
        "nothing was re-encoded, and the record says so: {:?}",
        report.images
    );
    submitted.cleanup();
}

/// The model is told, in words, that what it is looking at is a copy.
///
/// A model that reads a coordinate off a downscaled screenshot and does not know it was
/// downscaled is wrong by the scale factor, and no field in the record helps it: the sentence
/// the prompt carries is the only channel that reaches the model.
#[tokio::test(flavor = "multi_thread")]
async fn the_prompt_says_the_picture_was_re_encoded_and_at_what_size() {
    let png = real_png(2400, 900);
    let submitted = Fixture::new("stated", Route::Attachment, &png);
    submitted.run().await;
    let text = every_text(&submitted.last_request());
    assert!(
        text.contains("image re-encoded"),
        "the prompt states the copy: {text}"
    );
    assert!(
        text.contains("2400×900"),
        "the prompt states the original size: {text}"
    );
    assert!(
        text.contains(&format!("{}", pet_kernel::media::MAX_IMAGE_EDGE)),
        "the prompt states the size of what arrived: {text}"
    );
    submitted.cleanup();
}
