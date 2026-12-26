//! Historical images count in the prompt estimate before folding, and the prefix guard
//! notices when projected image parts are added, removed or changed.

use std::collections::BTreeMap;

use pet_context::{
    assemble_with_identity, message_tokens, BlobReader, ContextBudget, ContextIdentity,
    ContextState, History, Predecessor, PrefixVerdict, IMAGE_TOKEN_ESTIMATE,
};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Watermark, EVENTS_SCHEMA_VERSION};
use pet_kernel::ports::{ImagePart, ToolMediaFact, VISION_BASIS_NATIVE};
use pet_kernel::Identity;
use serde_json::{json, Value};

const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:p",
        "instance:i",
        1,
        "backend:b",
        "session:s",
        "branch:br",
    )
    .with_turn(turn)
}

fn event(sequence: u64, category: Category, turn: &str, at: &str, payload: Value) -> EventEnvelope {
    EventEnvelope {
        event_id: format!("event:e{sequence}"),
        schema_version: EVENTS_SCHEMA_VERSION.to_string(),
        category,
        identity: identity(turn),
        sequence,
        watermark: Watermark::durable(at, "tx-1", FsyncScope::ProcessKill),
        recorded_at: at.to_string(),
        payload,
    }
}

fn blob_ref(digest: &str, total: u64, preview: &str) -> Value {
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": total,
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn user(sequence: u64, turn: &str, at: &str, text: &str) -> EventEnvelope {
    let digest = sha256_digest(text.as_bytes());
    event(
        sequence,
        Category::UserIntent,
        turn,
        at,
        json!({
            "submissionId": format!("submission:s{sequence}"),
            "acceptanceReceiptRef": "receipt:r",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": blob_ref(&digest, text.len() as u64, text),
        }),
    )
}

fn assistant(sequence: u64, turn: &str, at: &str, text: &str) -> EventEnvelope {
    event(
        sequence,
        Category::ModelMessage,
        turn,
        at,
        json!({
            "requestId": format!("request:r{sequence}"),
            "providerId": "test",
            "modelId": "test-model",
            "finishReason": "tool_calls",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

fn tool_call(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    tool: &str,
    target: &str,
) -> EventEnvelope {
    let digest = sha256_digest(target.as_bytes());
    event(
        sequence,
        Category::ToolCall,
        turn,
        at,
        json!({
            "operationId": operation,
            "toolName": tool,
            "toolImplementationVersion": "fs-read-v1",
            "argumentsDigest": digest,
            "argumentsRef": blob_ref(&digest, target.len() as u64, target),
            "effectClass": "read",
            "target": {"normalizedTarget": target},
        }),
    )
}

fn media_fact(source: &str) -> ToolMediaFact {
    let sha256 = sha256_digest(PNG);
    ToolMediaFact {
        kind: "image".to_string(),
        source: source.to_string(),
        mime: "image/png".to_string(),
        sha256: sha256.clone(),
        bytes: PNG.len() as u64,
        wire_sha256: Some(sha256),
        wire_bytes: Some(PNG.len() as u64),
        data_base64: None,
        reason: None,
        wire_width: Some(1),
        wire_height: Some(1),
        reencode: None,
        vision_basis: VISION_BASIS_NATIVE.to_string(),
    }
}

fn tool_result(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    output_digest: &str,
    total: u64,
    media: Vec<ToolMediaFact>,
) -> EventEnvelope {
    let mut payload = json!({
        "operationId": operation,
        "outcome": "succeeded",
        "pairState": "paired",
        "outputRef": blob_ref(output_digest, total, "read a picture"),
    });
    if !media.is_empty() {
        payload["media"] = serde_json::to_value(media).expect("media facts serialize");
    }
    event(sequence, Category::ToolResult, turn, at, payload)
}

#[derive(Clone, Default)]
struct Images {
    bodies: BTreeMap<String, Vec<u8>>,
    /// Which image parts the reader returns for each `(operation, source)`.
    parts: BTreeMap<(String, String), Vec<ImagePart>>,
}

impl Images {
    fn put_body(&mut self, digest: &str, body: &str) {
        self.bodies
            .insert(digest.to_string(), body.as_bytes().to_vec());
    }

    fn part(source: &str, digest: &str) -> ImagePart {
        ImagePart {
            mime: "image/png".to_string(),
            sha256: digest.to_string(),
            source: source.to_string(),
            bytes: PNG.len() as u64,
            data_base64: pet_kernel::base64::encode(PNG),
        }
    }

    fn set(&mut self, operation: &str, source: &str, parts: Vec<ImagePart>) {
        self.parts
            .insert((operation.to_string(), source.to_string()), parts);
    }
}

impl BlobReader for Images {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.bodies.get(digest).cloned()
    }

    fn tool_media_image(&self, operation_id: &str, fact: &ToolMediaFact) -> Option<ImagePart> {
        self.parts
            .get(&(operation_id.to_string(), fact.source.clone()))?
            .first()
            .cloned()
    }
}

fn history_events() -> (Vec<EventEnvelope>, Images) {
    let mut images = Images::default();
    let body = "read a picture, output is text";
    let body_digest = sha256_digest(body.as_bytes());
    images.put_body(&body_digest, body);
    let events = vec![
        user(1, "turn:1", "2026-03-01T09:00:00.000Z", "look at a.png"),
        assistant(2, "turn:1", "2026-03-01T09:00:01.000Z", "reading it"),
        tool_call(
            3,
            "turn:1",
            "2026-03-01T09:00:02.000Z",
            "operation:img",
            "fs.read",
            "a.png",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-01T09:00:03.000Z",
            "operation:img",
            &body_digest,
            body.len() as u64,
            vec![media_fact("a.png")],
        ),
        user(5, "turn:2", "2026-03-01T09:01:00.000Z", "what is in it?"),
    ];
    (events, images)
}

fn budget(window: u64, reserve: u64) -> ContextBudget {
    ContextBudget {
        max_tokens: window,
        reserved_output_tokens: reserve,
        keep_recent_turns: 1,
        threshold_permille: 1000,
        retain_permille: 999,
        force_fold: false,
        cheap_layers: false,
    }
}

fn messages(state: &ContextState) -> Vec<pet_kernel::ports::ChatMessage> {
    let mut out = state.stable_prefix.clone();
    out.extend(state.dynamic_tail.iter().cloned());
    out
}

#[test]
fn a_historical_image_is_charged_before_folding_so_its_cost_alone_triggers_the_cut() {
    let (events, mut images) = history_events();
    images.set(
        "operation:img",
        "a.png",
        vec![Images::part(
            "a.png",
            &media_fact("a.png").wire_sha256.unwrap(),
        )],
    );
    let identity = ContextIdentity::anonymous();
    let generous = budget(200_000, 4_096);
    let with_image = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(None, false),
        &generous,
        &images,
        0,
        &identity,
    );
    let expected = message_tokens(&messages(&with_image));
    assert_eq!(
        with_image.estimated_tokens, expected,
        "the assembler estimate equals the message account, images included"
    );
    assert!(
        with_image
            .messages()
            .iter()
            .any(|message| message.images.len() == 1),
        "the history really carries the projected image"
    );
    assert!(
        with_image.compaction.is_none(),
        "the generous window does not fold"
    );

    // Text alone (the same assembly without the image's labelled estimate) fits this window
    // once the answer reserve is set aside; with the image charged it is over by one token,
    // so the fold must happen before anything else shrinks the request.
    let reserved = 1_024;
    let window = with_image
        .estimated_tokens
        .saturating_sub(IMAGE_TOKEN_ESTIMATE)
        .saturating_add(reserved)
        .saturating_add(1);
    let folded = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(None, false),
        &budget(window, reserved),
        &images,
        0,
        &identity,
    );
    assert!(
        folded.compaction.is_some(),
        "charging the historical image pushes the prompt over the window and triggers a fold"
    );
}

#[test]
fn the_prefix_guard_detects_image_parts_added_removed_or_changed_in_history() {
    let (events, mut images) = history_events();
    let identity = ContextIdentity::anonymous();
    let budget = budget(200_000, 4_096);
    let digest_a = media_fact("a.png").wire_sha256.unwrap();
    let digest_b = sha256_digest(b"another picture digest");

    images.set("operation:img", "a.png", Vec::new());
    let without = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(None, false),
        &budget,
        &images,
        0,
        &identity,
    );
    images.set(
        "operation:img",
        "a.png",
        vec![Images::part("a.png", &digest_a)],
    );
    let with_a = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(Some(&without), true),
        &budget,
        &images,
        0,
        &identity,
    );
    images.set(
        "operation:img",
        "a.png",
        vec![Images::part("a.png", &digest_b)],
    );
    let with_b = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(Some(&with_a), true),
        &budget,
        &images,
        0,
        &identity,
    );
    images.set("operation:img", "a.png", Vec::new());
    let removed = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(Some(&with_b), true),
        &budget,
        &images,
        0,
        &identity,
    );

    let wire = |state: &ContextState| {
        state
            .request_projection
            .as_ref()
            .expect("projection")
            .prefix_records
            .iter()
            .find(|record| record.kind == "tool_result")
            .and_then(|record| record.wire_digest.clone())
            .expect("the tool result states its wire digest")
    };
    let none_digest = wire(&without);
    let a_digest = wire(&with_a);
    let b_digest = wire(&with_b);
    let removed_digest = wire(&removed);
    assert_ne!(
        none_digest, a_digest,
        "adding an image changes the wire digest"
    );
    assert_ne!(
        a_digest, b_digest,
        "changing an image changes the wire digest"
    );
    assert_ne!(
        b_digest, removed_digest,
        "removing an image changes the wire digest"
    );
    assert_eq!(
        none_digest, removed_digest,
        "removing returns to the text-only wire bytes"
    );

    for (label, state) in [("add", &with_a), ("change", &with_b), ("remove", &removed)] {
        let assertion = state.prefix_assertion.as_ref().expect("compared");
        assert_eq!(
            assertion.verdict,
            PrefixVerdict::Violation,
            "{label}: an image mutation under the same durable record is prefix drift: {assertion:#?}"
        );
        assert!(
            !state
                .request_projection
                .as_ref()
                .expect("projection")
                .extends(match label {
                    "add" => without.request_projection.as_ref().unwrap(),
                    "change" => with_a.request_projection.as_ref().unwrap(),
                    _ => with_b.request_projection.as_ref().unwrap(),
                }),
            "{label}: a mutated image list is not an extension"
        );
    }
    assert_eq!(
        wire(&with_a),
        a_digest,
        "the digest names the image identity and position deterministically"
    );
}

/// A store that answers through the reader's **extension hooks**, the way the loop's own
/// reader does. A projection that wraps its reader for one assembly must still reach these
/// hooks: the trait defaults would silently drop the live projection and the images.
struct Extensions {
    inner: Images,
    live_event: String,
    projected: String,
}

impl BlobReader for Extensions {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.inner.read_blob(digest)
    }

    fn tool_media_image(&self, operation_id: &str, fact: &ToolMediaFact) -> Option<ImagePart> {
        self.inner.tool_media_image(operation_id, fact)
    }

    fn live_user_text(
        &self,
        event: &EventEnvelope,
        _history: &mut dyn Iterator<
            Item = (&pet_context::HistorySource, &pet_kernel::ports::ChatMessage),
        >,
    ) -> Option<pet_context::ProjectedUserText> {
        (event.event_id == self.live_event).then(|| {
            pet_context::ProjectedUserText::from_mapped_text(self.projected.clone(), Vec::new())
                .expect("a projection without spans is valid")
        })
    }
}

#[test]
fn a_projection_still_calls_its_readers_extension_hooks() {
    let (events, mut images) = history_events();
    let part = media_fact("a.png").wire_sha256.expect("a wire digest");
    images.set("operation:img", "a.png", vec![Images::part("a.png", &part)]);
    let live_event = events
        .iter()
        .rev()
        .find(|event| event.category == Category::UserIntent)
        .expect("a live ask")
        .event_id
        .clone();
    let reader = Extensions {
        inner: images,
        live_event,
        projected: "LIVE HOOK TEXT".to_string(),
    };
    let state = assemble_with_identity(
        "system prompt",
        History::of(&events),
        Predecessor::continuing(None, false),
        &budget(200_000, 4_096),
        &reader,
        0,
        &ContextIdentity::anonymous(),
    );
    let rendered = messages(&state);
    assert!(
        rendered
            .iter()
            .any(|message| message.text == "LIVE HOOK TEXT"),
        "the live projection hook still decides the request: {:?}",
        rendered
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
    );
    assert!(
        rendered.iter().any(|message| message.images.len() == 1),
        "the image hook's part is still admitted"
    );
}
