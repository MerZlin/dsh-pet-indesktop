use std::collections::BTreeMap;

use pet_context::{assemble, BlobReader, ContextBudget, ContextState, History};
use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Watermark, EVENTS_SCHEMA_VERSION};
use pet_kernel::ports::Role;
use pet_kernel::Identity;
use serde_json::{json, Value};

#[derive(Default)]
struct Blobs(BTreeMap<String, Vec<u8>>);

impl BlobReader for Blobs {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get(digest).cloned()
    }
}

fn budget(cheap: bool) -> ContextBudget {
    ContextBudget {
        max_tokens: 200_000,
        reserved_output_tokens: 4_096,
        keep_recent_turns: 4,
        threshold_permille: 1000,
        retain_permille: 999,
        force_fold: false,
        cheap_layers: cheap,
    }
}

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

fn event(sequence: u64, category: Category, turn: &str, payload: Value) -> EventEnvelope {
    EventEnvelope {
        event_id: format!("event:cont-{sequence}"),
        schema_version: EVENTS_SCHEMA_VERSION.to_string(),
        category,
        identity: identity(turn),
        sequence,
        watermark: Watermark::durable(
            "2026-03-05T08:00:00.000Z",
            "tx-cont",
            FsyncScope::ProcessKill,
        ),
        recorded_at: "2026-03-05T08:00:00.000Z".to_string(),
        payload,
    }
}

fn render_result(tool_name: &str, body: Vec<u8>, cheap: bool) -> (String, String, ContextState) {
    let total_bytes = body.len() as u64;
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut blobs = Blobs::default();
    blobs.0.insert(digest.clone(), body);
    let args_digest = pet_kernel::canonical::sha256_digest(b"{}");
    let events = vec![
        event(
            1,
            Category::UserIntent,
            "turn:1",
            json!({
                "contentRef": {"digest": "sha256:".to_string() + &"b".repeat(64), "preview": "read it"},
            }),
        ),
        event(
            2,
            Category::ToolCall,
            "turn:1",
            json!({
                "operationId": "operation:c1",
                "toolName": tool_name,
                "argumentsDigest": args_digest,
                "effectClass": "read",
                "target": {"normalizedTarget": "target", "targetKind": "file"},
            }),
        ),
        event(
            3,
            Category::ToolResult,
            "turn:1",
            json!({
                "operationId": "operation:c1",
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": {"digest": digest, "totalBytes": total_bytes},
                "truncated": false,
            }),
        ),
    ];
    let state = assemble(
        "system",
        History::of(&events),
        None,
        &budget(cheap),
        &blobs,
        0,
    );
    let message = state
        .messages()
        .into_iter()
        .find(|message| message.role == Role::Tool)
        .expect("tool message");
    (message.text, digest, state)
}

fn recall_call_from(text: &str) -> Value {
    let at = text
        .find("recall {")
        .unwrap_or_else(|| panic!("no executable recall call in delivered text: {text}"));
    let json_start = at + "recall ".len();
    let end = text[json_start..]
        .find('}')
        .expect("recall call JSON closes")
        + json_start;
    serde_json::from_str(&text[json_start..=end]).expect("valid recall arguments JSON")
}

fn elided_range(text: &str) -> (usize, usize) {
    let at = text.find("..=").expect("marker names elided range");
    let start = text[..at]
        .char_indices()
        .rev()
        .find(|(_, ch)| !ch.is_ascii_digit())
        .map(|(i, ch)| i + ch.len_utf8())
        .unwrap_or(0);
    let first: usize = text[start..at].parse().expect("first");
    let last: usize = text[at + 3..]
        .chars()
        .take_while(char::is_ascii_digit)
        .collect::<String>()
        .parse()
        .expect("last");
    (first, last)
}

#[test]
fn over_ceiling_unaddressable_text_keeps_a_recall_call_at_the_exact_cut() {
    let mut body = String::from("START-HEAD\n");
    for index in 0..1_100 {
        body.push_str(&format!(
            "第{index:04}行：中文内容行带有独特编号与正文，不会被当成重复行或进度条。\n"
        ));
    }
    body.push_str("END-TAIL");
    let total = body.chars().count();
    assert!(total > pet_kernel::tool_delivery::TOOL_DELIVERY_MAX_CHARS);
    let (delivered, digest, _) = render_result("custom.read.log", body.as_bytes().to_vec(), true);
    assert!(
        delivered.chars().count() <= 24_000 + pet_context::DELIVERY_MARKER_CHARS,
        "bounded delivery: {} chars",
        delivered.chars().count()
    );
    assert!(
        delivered.contains(&digest),
        "digest survives the marker: {delivered}"
    );
    let call = recall_call_from(&delivered);
    assert_eq!(call["digest"], json!(digest));
    let offset = call["offset"].as_u64().expect("byte offset") as usize;
    let (first, last) = elided_range(&delivered);
    let expected_offset: usize = body.chars().take(first - 1).map(char::len_utf8).sum();
    assert_eq!(
        offset, expected_offset,
        "offset lands on the first omitted character"
    );
    assert!(body.is_char_boundary(offset));
    let omitted_chars = body[offset..].chars().count();
    assert!(omitted_chars > last - first);
    assert!(body[offset..].chars().take(1).next().is_some());
    assert!(delivered.contains("END-TAIL"));
}

#[test]
fn a_short_omitted_middle_caps_first_recall_page_by_its_byte_span() {
    let mut body = String::new();
    for index in 0..180 {
        body.push_str(&format!(
            "line {index:04}: distinct plain body text for the reader to inspect\n"
        ));
    }
    let (delivered, _, _) = render_result("custom.text", body.as_bytes().to_vec(), true);
    let call = recall_call_from(&delivered);
    let offset = call["offset"].as_u64().expect("offset") as usize;
    let max_bytes = call["maxBytes"].as_u64().expect("maxBytes") as usize;
    let (first, last) = elided_range(&delivered);
    let expected_offset: usize = body.chars().take(first - 1).map(char::len_utf8).sum();
    let omitted_bytes = body.chars().take(last).map(char::len_utf8).sum::<usize>() - offset;
    assert_eq!(offset, expected_offset);
    assert_eq!(
        max_bytes, omitted_bytes,
        "first page fetches the hole, not a page of tail overlap"
    );
    assert!((1..=6_000).contains(&max_bytes));
}

#[test]
fn over_ceiling_structured_json_keeps_tail_and_recovers_the_omitted_middle() {
    let middle = "中间段内容与具体结论。".repeat(2_000);
    let summary = format!("开头结论。{middle}SECTION-2-8-AND-2-9-OMITTED-MIDDLE{middle}最终风险清单与未做事项-FINAL-TAIL-MARK");
    let json_body = serde_json::to_string(&json!({
        "taskId": "task:fixture",
        "status": "committed",
        "summary": summary,
        "verificationState": "unverified",
    }))
    .unwrap();
    assert!(json_body.chars().count() > 24_000);
    let (delivered, digest, _) = render_result("task.read", json_body.as_bytes().to_vec(), true);
    assert!(
        delivered.chars().count() <= 24_000 + pet_context::DELIVERY_MARKER_CHARS,
        "bounded delivery: {}",
        delivered.chars().count()
    );
    assert!(
        delivered.contains("FINAL-TAIL-MARK"),
        "the tail of the JSON payload reaches the model instead of only its head"
    );
    assert!(delivered.contains("开头结论。"));
    let call = recall_call_from(&delivered);
    assert_eq!(call["digest"], json!(digest));
    let offset = call["offset"].as_u64().expect("byte offset") as usize;
    assert!(json_body.is_char_boundary(offset));
    assert!(json_body[offset..].contains("SECTION-2-8-AND-2-9-OMITTED-MIDDLE"));

    let (legacy, _, _) = render_result("task.read", json_body.as_bytes().to_vec(), false);
    let total = json_body.chars().count();
    let prefix: String = json_body.chars().take(24_000).collect();
    assert_eq!(
        legacy,
        format!("{prefix}\n[tool output truncated: showed 24000 of {total} characters]"),
        "cheap_layers=false keeps the fold-only bytes"
    );
}

#[test]
fn noise_swept_cjk_micro_compaction_gives_a_safe_char_boundary_recall_offset() {
    let mut body = String::new();
    for i in 0..450 {
        if i < 90 {
            body.push_str(&format!("progress: {i}%\n"));
        }
        body.push_str(&format!(
            "第{i:03}行：中文正文内容保持各不相同，长度足够形成一次微压缩。\n"
        ));
    }
    let sentinel = "UNSEEN-CJK-SENTINEL-中文锚点";
    let body = body.replace("第260行：", &format!("{sentinel}\n第260行："));
    let (delivered, digest, _) = render_result("fs.search", body.as_bytes().to_vec(), true);
    assert!(delivered.contains("noise dropped") || delivered.contains("recall {"));
    let call = recall_call_from(&delivered);
    assert_eq!(call["digest"], json!(digest));
    let offset = call["offset"].as_u64().expect("byte offset") as usize;
    assert!(
        body.is_char_boundary(offset),
        "offset is on a UTF-8 char boundary"
    );
    assert!(
        body[offset..].contains(sentinel),
        "reading from the stated recall offset never skips past the omitted sentinel"
    );
}

#[test]
fn a_single_overlong_line_recovers_from_its_exact_byte_cut() {
    let body = "长".repeat(30_000);
    let (delivered, _, _) = render_result("custom.stream", body.as_bytes().to_vec(), true);
    let call = recall_call_from(&delivered);
    let offset = call["offset"].as_u64().expect("byte offset") as usize;
    assert_eq!(offset, 14_400 * "长".len());
    assert!(body.is_char_boundary(offset));
}

#[test]
fn non_utf8_recorded_bytes_offer_digest_recall_without_a_wrong_byte_offset() {
    let mut raw = b"BINARY-START\n".to_vec();
    for i in 0..8_000u32 {
        raw.extend_from_slice(format!("row {i} ").as_bytes());
        raw.extend_from_slice(&[0xff, 0xfe, 0x80]);
        raw.push(b'\n');
    }
    let (delivered, digest, _) = render_result("custom.bytes", raw, true);
    let call = recall_call_from(&delivered);
    assert_eq!(call["digest"], json!(digest));
    assert!(
        call.get("offset").is_none(),
        "lossy UTF-8 replacement breaks byte-offset math, so offset is omitted: {call}"
    );
}

#[test]
fn a_paged_envelope_with_unshrinkable_fields_cannot_exceed_the_ceiling() {
    let padded = json!({
        "text": "x".repeat(100),
        "startChar": 0,
        "totalChars": 60_100,
        "paragraphs": [{"text": "y".repeat(60_000)}],
    })
    .to_string();
    let (delivered, _, _) = render_result("doc.read", padded.as_bytes().to_vec(), true);
    assert!(
        delivered.chars().count() <= 24_000 + 256,
        "unshrinkable envelope fields must fall back to the bounded cut, not ship 60k JSON: {} chars",
        delivered.chars().count()
    );
}
