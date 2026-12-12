//! W23 / IMG-E2E: a huge picture, a whole turn, and a stop arriving while it is in flight.
//!
//! W21 (`h0_w21_image_scale.rs`) pins *what* goes on the wire — the same copy from both
//! routes — with a 2400×900 picture: over the edge budget, small enough not to be a load
//! test. This file asks the question that one deliberately leaves open. A real screenshot
//! is 64 megapixels, and the cost of it is only visible end to end: a tool reads it, the
//! turn decodes and re-encodes it, the request carries it, the model answers. Two things
//! nobody has measured at turn level are measured here — that the turn comes back at all,
//! and that a cancel requested while that decode is running still returns instead of
//! leaving the turn parked in it.
//!
//! The only number this file asserts about time is a loose ceiling, and it is not a
//! performance gate: a loaded machine legitimately takes longer. It is the difference
//! between "the turn returned" and "the turn hung", nothing finer.
//!
//! Everything else is measured off the request body the loop actually sent, as in W21.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_kernel::event::TerminalState;
use pet_kernel::ports::{PermissionMode, VerifyMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, LoopError, NullDisplay, ProcessVerifier, ScriptedBroker,
    SharedSteering, TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

/// One turn with one picture, read by the model's own `fs.read` call.
///
/// The shape W21's fixture has, cut down to the route these two tests use: both of them
/// measure what the *read* route costs when the file is huge, so the attachment route and
/// the enum that selected between them are not here. The `CancelToken` is a parameter
/// rather than a fixture-owned field, because a test that wants to stop the turn has to
/// hold the same handle the turn holds.
struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, picture: &[u8]) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-image-e2e-{label}-{}-{}",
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
            "instance:image-e2e",
            1,
        ))
        .expect("store opens");
        // The model's own shape: read the picture, then answer. The tool call is what puts
        // the file in front of the scaler at all; without it the turn would cost nothing.
        let script = Script::from_json(
            &json!({
                "providerId": "test-scripted",
                "modelId": "test-model",
                "limits": {"contextWindow": 131_072, "maxOutputTokens": 8_192},
                "capabilities": {"imageInput": "supported"},
                "turns": [
                    {"toolCalls": [{"name": "fs.read", "arguments": {"path": "shot.png"}}],
                     "finishReason": "tool_use"},
                    {"text": "看到了。", "finishReason": "stop"},
                ],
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
                "instance:image-e2e",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    /// The turn, run to whatever end it reaches. `Err` is a loop failure, not an outcome.
    async fn run_with(&self, cancel: CancelToken) -> Result<TurnReport, LoopError> {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let payload = json!({
            "text": "看一下这张图。",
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
                    cancel,
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
    }

    /// The same turn with a token nobody cancels.
    async fn run(&self) -> TurnReport {
        self.run_with(CancelToken::new())
            .await
            .expect("a turn that nobody cancels returns a report: a loop error here means the turn is not an outcome but a failure")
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

/// The huge picture both tests share: 8000×8000 is 64 megapixels, well inside the
/// `MAX_IMAGE_PIXELS` guard and eight times over the edge budget, so a turn that accepts it
/// has to decode all of it and re-encode a copy — the work the timing is measuring.
fn megapixel_picture() -> Vec<u8> {
    let png = real_png(8000, 8000);
    assert_eq!(
        pet_kernel::media::image_dimensions(&png),
        Some((8000, 8000)),
        "the fixture really is a 64-megapixel PNG, not bytes that merely claim to be one"
    );
    assert!(
        png.len() as u64 <= pet_kernel::media::MAX_PICTURE_BYTES,
        "the fixture is under the file ceiling one picture may carry: {} byte(s) of {}",
        png.len(),
        pet_kernel::media::MAX_PICTURE_BYTES
    );
    png
}

// ---------------------------------------------------------------------------
// 1. A 64-megapixel picture travels through a whole turn, in bounded time.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_64_megapixel_picture_reaches_the_wire_in_bounded_time() {
    let png = megapixel_picture();
    let fixture = Fixture::new("e2e-64mp", &png);

    let started = Instant::now();
    let report = fixture.run().await;
    let elapsed = started.elapsed();

    // A loose ceiling on purpose: this is not a performance gate — a busy machine is allowed
    // to take minutes — it is the one thing that separates "the picture went out" from "the
    // turn sat in a 64-megapixel decode forever". The measured number is printed below; the
    // assertion only has to catch a hang.
    assert!(
        elapsed <= Duration::from_secs(120),
        "a turn carrying a 64-megapixel picture returned, but took {elapsed:?}, past the 120 s \
         hang ceiling this test allows"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the turn finished at 64 megapixels instead of failing on the picture: {:?}",
        report.reason_codes
    );

    let request = fixture.last_request();
    let parts = image_parts(&request);
    assert_eq!(
        parts.len(),
        1,
        "exactly one picture reached the wire — the huge one, scaled — not zero and not a \
         refusal: {}",
        every_text(&request)
    );

    // The wire budget, measured on the text that would actually be sent.
    let data_base64 = parts[0]["dataBase64"]
        .as_str()
        .expect("the image part carries the copy's bytes as text");
    let base64_chars = data_base64.chars().count();
    assert!(
        base64_chars as u64 <= pet_kernel::media::MAX_BASE64_BYTES,
        "the copy's base64 is {base64_chars} character(s), over the {} byte ceiling one \
         picture may carry on the wire",
        pet_kernel::media::MAX_BASE64_BYTES
    );

    // And the copy is what the header says it is: a real image, inside the edge budget.
    let sent = from_base64(data_base64);
    let (sent_width, sent_height) = pet_kernel::media::image_dimensions(&sent)
        .expect("the copy is still an image a decoder can name and measure");
    assert!(
        sent_width <= pet_kernel::media::MAX_IMAGE_EDGE
            && sent_height <= pet_kernel::media::MAX_IMAGE_EDGE,
        "the copy is {sent_width}×{sent_height}, past the {} edge budget",
        pet_kernel::media::MAX_IMAGE_EDGE
    );

    // Measured, not asserted: what this turn actually cost. A reader comparing two builds
    // needs the numbers, and a test that only prints its failures leaves them to be guessed.
    eprintln!(
        "[w23] 64 MP end to end: {elapsed:?} ({:.2} s) for 8000×8000 source ({} byte(s) on \
         disk) → {} base64 character(s) = {} byte(s) sent at {sent_width}×{sent_height}",
        elapsed.as_secs_f64(),
        png.len(),
        base64_chars,
        sent.len(),
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. A stop that arrives while the huge picture is being processed still returns.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn cancelling_a_turn_that_is_processing_a_huge_picture_still_returns() {
    let png = megapixel_picture();
    let fixture = Fixture::new("cancel-64mp", &png);

    // The turn's own handle, cloned: one end goes into the turn, the other into a task that
    // signals it 200 ms in — while the picture is being decoded and re-encoded, which is the
    // only window this test is about.
    let cancel = CancelToken::new();
    let stopper = cancel.clone();
    let trigger = tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(200)).await;
        stopper.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    });

    let started = Instant::now();
    let outcome = fixture.run_with(cancel).await;
    let elapsed = started.elapsed();
    trigger
        .await
        .expect("the cancelling task runs to its own end");

    // What this test is about: a stop during the heavy work must not turn the turn into an
    // error or into a turn that never comes back. `Err` is a loop failure, not an outcome.
    let report = outcome.expect(
        "a cancelled turn returns a report: cancellation is an outcome the loop records, so an \
         error here means the stop became a failure instead",
    );
    assert!(
        elapsed <= Duration::from_secs(120),
        "the cancelled turn returned, but took {elapsed:?}, past the 120 s hang ceiling this \
         test allows"
    );

    // Either end is correct, and which one it is is a fact worth printing rather than
    // asserting: the scaling may already have finished inside the 200 ms, in which case the
    // turn completed normally and nothing was cancelled at all.
    let sent_parts = fixture
        .provider
        .last_request()
        .map(|request| {
            image_parts(&serde_json::to_value(&request).expect("request serializes")).len()
        })
        .unwrap_or(0);
    eprintln!(
        "[w23] cancel ~200 ms into 64 MP: turn returned in {elapsed:?} ({:.2} s), \
         terminal_state {:?}, reason_codes {:?}, image part(s) on the last request: {sent_parts}",
        elapsed.as_secs_f64(),
        report.terminal_state,
        report.reason_codes,
    );

    assert!(
        matches!(
            report.terminal_state,
            TerminalState::Completed | TerminalState::Cancelled
        ),
        "a stop during the picture's decode ends in Completed (the work was already done) or \
         Cancelled (the stop was seen), never a failure state: {:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );

    fixture.cleanup();
}
