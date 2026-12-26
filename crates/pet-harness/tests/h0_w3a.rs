//! W3a: the three facts a harness turn must be able to establish at the wire.
//!
//! Everything here is driven through the real `Harness` (real SQLite store, real lease,
//! real turn driver, real tool registry) and a real HTTP loopback endpoint, so the
//! assertion is about **the bytes the model was actually sent** — not about a tool unit
//! test, and not about what a scripted provider was told.
//!
//! 1. **X10 / A06** — after a compaction replaced the history with a summary, the model can
//!    read the evidence back: `recall` is offered, the listing it prints carries a digest,
//!    and the bytes behind that digest appear in the *next* request body. Before the
//!    wiring this failed at the first step: the turn's tool table had no `recall` at all,
//!    so "the full history remains in the durable log" was a claim with no tool behind it.
//! 2. **X13 / B06** — `fs.read` pages a large file in a real turn: the model gets a window,
//!    follows the pointer it was given, reads the rest, and the second segment shows up in
//!    the following request body. The tool unit test proved the window arithmetic; this
//!    proves the model can *see* where to continue.
//! 3. **B12 / F14** — an image a **tool read during the turn** becomes an image block on the
//!    wire, with the two SHAs kept apart (the file's own bytes vs the bytes that were
//!    converted for the wire). An image that already travelled with the submission cannot
//!    stand in for this: the assertion is that the block appears in the request body that
//!    comes *after* the tool result, and that no earlier body carried it.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::{CapabilityState, ModelCapabilities, ModelLimits};
use pet_kernel::{AcceptOutcome, Identity};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_rpc::Backend;

/// A run of bytes that appears nowhere except in the file the tool read.
fn marker(label: &str) -> String {
    format!("EVIDENCE-{label}-0x8f3a1c7d")
}

/// The sentence every compaction summary request opens with (W9-SUMKEY/F4).
///
/// A copy of `pet_context::SUMMARY_REQUEST_RULE`'s first clause rather than an import:
/// this file proves facts about the **bytes on the wire** and does not link the context
/// assembler. If that opening ever changes, a summary request stops being recognised
/// here, it consumes a scripted index, and the recall assertions below fail — so the
/// copy is guarded by the very test that depends on it.
const SUMMARY_REQUEST_MARKER: &str = "You are compacting earlier turns of the same task";

/// A summary the model could really have written: `unfinished` is the only required key.
const SUMMARY_ANSWER: &str = r#"{"unfinished":[],"facts":[],"decisions":[]}"#;

/// Whether this request body is the harness asking for a compaction summary.
fn is_summary_request(body: &str) -> bool {
    body.contains(SUMMARY_REQUEST_MARKER)
}

// ---------------------------------------------------------------------------
// Loopback endpoint: a real HTTP endpoint whose answer depends on the request
// ---------------------------------------------------------------------------

/// What the endpoint answers for one request, given the request body it just read.
type Reply = Arc<dyn Fn(usize, &str) -> String + Send + Sync>;

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start(reply: Reply) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&bodies);
        let seen = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&seen);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let recorded = Arc::clone(&recorded);
                let reply = Arc::clone(&reply);
                let counter = Arc::clone(&counter);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    // A compaction summary request is harness machinery, not a turn of the
                    // conversation this file scripts. Answering it out of the scripted list
                    // would shift every later index by one — which is exactly how the recall
                    // assertions below started comparing the wrong request once the summary
                    // became a real model request (W9-SUMKEY §5-B, W11-RED). It is answered
                    // here, is not recorded, and consumes no scripted turn.
                    let payload = if is_summary_request(&body) {
                        final_text_body(SUMMARY_ANSWER)
                    } else {
                        let index = counter.fetch_add(1, Ordering::SeqCst);
                        recorded.lock().expect("bodies").push(body.clone());
                        reply(index, &body)
                    };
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
        }
    }

    fn bodies(&self) -> Vec<String> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn provider(
        &self,
        limits: ModelLimits,
        capabilities: ModelCapabilities,
    ) -> Arc<OpenAiCompatProvider> {
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits)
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
        if buffer.len() > 8 * 1024 * 1024 {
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

fn sse(value: &Value) -> String {
    let mut line = String::from("data: ");
    line.push_str(&value.to_string());
    line.push_str("\n\n");
    line
}

/// One complete tool call on the wire, plus the terminator: the shape a real endpoint
/// produces for a single-call round.
fn tool_call_body(wire_name: &str, arguments: &Value) -> String {
    let call = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_w3a",
                "type": "function",
                "function": {"name": wire_name, "arguments": arguments.to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

fn final_text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-done",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

// ---------------------------------------------------------------------------
// A real harness on a temp root
// ---------------------------------------------------------------------------

const SESSION: &str = "session:w3a";
const BRANCH: &str = "branch:main";

fn identity() -> Identity {
    Identity::new(
        "profile:w3a",
        "instance:w3a",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-h0-w3a-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn harness_with(root: &Path, provider: Arc<dyn pet_kernel::Provider>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:w3a".to_string();
    config.instance_id = "instance:w3a".to_string();
    config.instance_epoch = 1;
    config.loop_config.max_output_tokens = Some(400);
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    )
}

async fn run_turn(harness: &Arc<Harness>, ordinal: usize, text: &str) -> String {
    let identity = identity();
    let submission = format!("submission:w3a-{ordinal}");
    let payload = json!({"text": text, "verification": null});
    let receipt = match harness.accept(&identity, &submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, &submission, &payload)
        .expect("the turn starts")
        .expect("the harness names its turn");
    let deadline = Instant::now() + Duration::from_secs(60);
    while Instant::now() < deadline {
        if harness.running_turn(SESSION, BRANCH).is_none() {
            return submission;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("the branch still claims a running turn");
}

/// The `sha256:…` digest of the first record an earlier recall listing printed, taken out
/// of the request body the endpoint just received — this is the model reading a citation
/// it was given, not a number the test already knew. The listing now carries every
/// model-visible record (the old raw log stopped inside the first turn's plumbing), so the
/// first printed digest is the first ledger's result, where the evidence lives.
fn first_listing_digest(body: &str) -> Option<String> {
    const HINT: &str = "read it with recall digest=sha256:";
    let at = body.find(HINT)? + HINT.len();
    let hex: String = body[at..]
        .chars()
        .take_while(|c| c.is_ascii_hexdigit())
        .collect();
    if hex.len() == 64 {
        Some(format!("sha256:{hex}"))
    } else {
        None
    }
}

/// The `continuation` arguments an earlier `fs.read` answer printed.
fn last_continuation_line(body: &str) -> Option<u64> {
    let at = body.rfind("continue with fs.read startLine=")?;
    let tail = &body[at + "continue with fs.read startLine=".len()..];
    let digits: String = tail.chars().take_while(|c| c.is_ascii_digit()).collect();
    digits.parse().ok()
}

// ---------------------------------------------------------------------------
// X10 / A06: the record a compaction summarized is still readable
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_compacted_turn_reads_its_own_evidence_back_through_recall() {
    let root = temp_root("recall");
    let workspace = root.join("workspace");
    let evidence = marker("COMPACTED");
    let answer_evidence = evidence.clone();
    // Three turns' worth of file bodies: the fourth request of the run cannot hold them, so
    // the turn before it folds them into a summary — exactly the state A06 is about ("the
    // full history remains in the durable log" with nothing able to read it). The evidence
    // is written into the *first* file, so it is behind whatever cut the run makes.
    for index in 1..=3 {
        let mut body = String::new();
        if index == 1 {
            body.push_str(&evidence);
            body.push('\n');
        }
        for line in 0..340 {
            body.push_str(&format!(
                "ledger {index} line {line:04} of what the model read
"
            ));
        }
        std::fs::write(workspace.join(format!("ledger{index}.txt")), &body).expect("seed file");
    }

    // Three reading turns, then a question that has to go back to the record.
    let reply: Reply = Arc::new(move |index: usize, body: &str| match index {
        0 => tool_call_body("fs_read", &json!({"path": "ledger1.txt"})),
        1 => final_text_body("read ledger 1"),
        2 => tool_call_body("fs_read", &json!({"path": "ledger2.txt"})),
        3 => final_text_body("read ledger 2"),
        4 => tool_call_body("fs_read", &json!({"path": "ledger3.txt"})),
        5 => final_text_body("read ledger 3"),
        6 => tool_call_body("recall", &json!({"fromSequence": 1, "limit": 20})),
        7 => match first_listing_digest(body) {
            Some(digest) => tool_call_body("recall", &json!({"digest": digest})),
            None => final_text_body("no digest was printed"),
        },
        _ => final_text_body(&format!("the evidence was {answer_evidence}")),
    });
    let endpoint = Endpoint::start(reply).await;
    // Leave room for one complete `fs.read` window, not all three ledgers.
    let limits = ModelLimits::declared(20_000, 400).expect("limits");
    let harness = harness_with(
        &root,
        endpoint.provider(limits, ModelCapabilities::from_limits(limits)),
    );

    for (ordinal, text) in [
        (1, "read ledger 1"),
        (2, "read ledger 2"),
        (3, "read ledger 3"),
    ] {
        run_turn(&harness, ordinal, text).await;
    }
    // The cut is the premise of this test, so it is asserted before anything about recall.
    let events = harness
        .store()
        .read_events(SESSION, BRANCH, 1, 500)
        .expect("read the branch");
    assert!(
        events
            .iter()
            .any(|event| event.category == Category::ContextCompaction),
        "the run must have written a context_compaction record before the recall turn"
    );
    run_turn(&harness, 4, "what did the first ledger's first line say?").await;

    let bodies = endpoint.bodies();
    for (index, body) in bodies.iter().enumerate() {
        eprintln!("--- request {index}: {} bytes", body.len());
    }
    // 1. The tool the model needs is offered: `recall` is in the request's tool table.
    assert!(
        bodies[0].contains("\"recall\""),
        "the turn's tool table must carry `recall` once a store is wired into the harness"
    );
    // 2. The listing prints the digest that opens the recorded output, and it is answered
    //    after the cut: by then the evidence is nowhere in the prompt, so the digest is the
    //    only handle the model has left.
    let listing = bodies
        .iter()
        .position(|body| body.contains("read it with recall digest="))
        .expect("a listing must print the digest that opens the recorded output");
    assert!(
        !bodies[listing].contains(&evidence),
        "the cut must have removed the evidence from the prompt before recall restores it"
    );
    assert!(
        bodies.len() > listing + 1,
        "the listing must be followed by a request that carries its answer          (listing={listing}, requests={})",
        bodies.len()
    );
    // 3. The bytes reach the model in the very next request — the only thing added between
    //    those two is the `recall digest=…` answer, so nothing else could have produced
    //    them. The request that carried the listing did not have them (asserted above).
    assert!(
        bodies[listing + 1].contains(&evidence),
        "the recalled bytes must reach the model in the request after the recall answer"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn recall_delivers_every_byte_of_a_repeated_page_before_advancing() {
    const PAGE_BYTES: usize = pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES;
    const TAIL: &str = "the next page starts here\n";
    let line = "inventory row: same\n";
    let ascii = line.repeat(PAGE_BYTES / line.len());
    assert_eq!(ascii.len(), PAGE_BYTES);
    let chinese = format!("{}中文正文", "叙".repeat(PAGE_BYTES / 3 - 1) + "a");
    let mixed = format!("{}🙂混合✅", "b".repeat(PAGE_BYTES - 2));
    let mut checks = Vec::new();
    for (name, prefix, max_bytes) in [
        ("ASCII", ascii.as_str(), PAGE_BYTES),
        ("中文", chinese.as_str(), PAGE_BYTES - 1),
        ("中文", chinese.as_str(), PAGE_BYTES),
        ("emoji", mixed.as_str(), PAGE_BYTES),
    ] {
        let full = format!("{prefix}{TAIL}");
        let (next, first, second) = recall_two_pages(&full, max_bytes).await;
        let joined = format!("{first}{second}");
        let diff = joined
            .bytes()
            .zip(full.bytes())
            .filter(|(a, b)| a != b)
            .count()
            + joined.len().abs_diff(full.len());
        let replacements = joined.matches('\u{fffd}').count();
        eprintln!(
            "{name}/{max_bytes}: (0,{}, {next}) ({next},{}, EOF) diff={diff} U+FFFD={replacements}",
            first.len(),
            second.len(),
        );
        checks.push((name, max_bytes, next, first.len(), diff, replacements));
    }
    for (name, max_bytes, next, delivered, diff, replacements) in checks {
        assert_eq!(
            (diff, replacements),
            (0, 0),
            "{name}/{max_bytes}: byte-exact round trip"
        );
        assert_eq!(
            next, delivered,
            "{name}/{max_bytes}: cursor vs delivered bytes"
        );
        assert!(
            delivered <= max_bytes,
            "{name}/{max_bytes}: page exceeds limit"
        );
    }
}

async fn recall_two_pages(full: &str, max_bytes: usize) -> (usize, String, String) {
    let root = temp_root("recall-repeated-page");
    let digest = pet_kernel::canonical::sha256_digest(full.as_bytes());
    let reply: Reply = Arc::new(move |index, body| match index {
        0 => tool_call_body("recall", &json!({"digest": digest, "maxBytes": max_bytes})),
        1 => match last_tool_content(body).as_deref().and_then(recall_page) {
            Some((next_offset, _)) => {
                tool_call_body("recall", &json!({"digest": digest, "offset": next_offset}))
            }
            _ => final_text_body("no recall cursor was delivered"),
        },
        _ => final_text_body("read to the end"),
    });
    let endpoint = Endpoint::start(reply).await;
    let limits = ModelLimits::declared(131_072, 8_192).expect("limits");
    let harness = harness_with(
        &root,
        endpoint.provider(limits, ModelCapabilities::from_limits(limits)),
    );
    let store = harness.store();
    let blob = store
        .put_blob(full.as_bytes())
        .expect("archive the inventory");
    let events = store
        .append_events(vec![pet_store::NewEvent::new(
            "event:inventory",
            Category::ToolResult,
            &identity().with_turn("turn:inventory"),
            json!({
                "operationId": "operation:inventory",
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": blob,
            }),
        )])
        .expect("record the inventory output");
    store
        .publish_through(SESSION, BRANCH, events[0].sequence)
        .expect("publish the inventory output");
    run_turn(&harness, 1, "read the entire recorded inventory").await;

    let bodies = endpoint.bodies();
    let first = last_tool_content(&bodies[1]).expect("first recall result on wire");
    let (next_offset, delivered) =
        recall_page(&first).unwrap_or_else(|| panic!("missing recall cursor: {first:?}"));
    let second = last_tool_content(&bodies[2]).expect("second recall result on wire");
    drop(harness);
    std::fs::remove_dir_all(root).expect("remove inventory and store");

    assert!(recall_page(&second).is_none(), "expected EOF");
    (next_offset, delivered.to_owned(), second)
}

fn last_tool_content(body: &str) -> Option<String> {
    let request: Value = serde_json::from_str(body).ok()?;
    request["messages"]
        .as_array()?
        .iter()
        .rev()
        .find(|message| message["role"] == "tool")?["content"]
        .as_str()
        .map(str::to_owned)
}

fn recall_page(content: &str) -> Option<(usize, &str)> {
    let (summary, page) = content.split_once("\n\n")?;
    let (_, cursor) = summary.rsplit_once("continue with recall ")?;
    let cursor: Value = serde_json::from_str(cursor.trim_end_matches(']')).ok()?;
    Some((cursor["offset"].as_u64()? as usize, page))
}

// ---------------------------------------------------------------------------
// X13 / B06: fs.read pages a real file inside a real turn
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_real_turn_follows_the_read_pointer_and_sees_the_second_window() {
    let root = temp_root("fsread");
    let workspace = root.join("workspace");
    let head = marker("WINDOW-ONE");
    let tail = marker("WINDOW-TWO");
    // Two distinctive ends, 40 KB apart, so one 73-line window cannot reach the other.
    let mut big = String::new();
    big.push_str(&head);
    while big.len() < 40_000 {
        big.push_str("middle line of a file that is far too long for one answer\n");
    }
    big.push_str(&tail);
    std::fs::write(workspace.join("big.txt"), &big).expect("seed file");

    // The model reads a window, then follows the pointer the answer printed, then answers.
    // The script stops after the final window (691 lines at 73 per window = 10 reads): the
    // body still carries older pointer lines in its history, so scanning the whole body
    // would keep re-reading the last pointed window forever.
    let reply: Reply = Arc::new(|index: usize, body: &str| {
        if index == 0 {
            return tool_call_body("fs_read", &json!({"path": "big.txt", "lineCount": 73}));
        }
        if index >= 10 {
            return final_text_body("read to the end");
        }
        // Follow the pointer the answer printed, window after window.
        match last_continuation_line(body) {
            Some(line) => tool_call_body(
                "fs_read",
                &json!({"path": "big.txt", "startLine": line, "lineCount": 73}),
            ),
            None => final_text_body("read to the end"),
        }
    });
    let endpoint = Endpoint::start(reply).await;
    let limits = ModelLimits::declared(131_072, 8_192).expect("limits");
    let harness = harness_with(
        &root,
        endpoint.provider(limits, ModelCapabilities::from_limits(limits)),
    );

    run_turn(&harness, 1, "read big.txt all the way to the end").await;

    let bodies = endpoint.bodies();
    assert!(
        bodies.len() >= 2,
        "the read must produce a second request, got {}",
        bodies.len()
    );
    assert!(
        bodies[1].contains(&head),
        "the first request after the read must carry the first window"
    );
    assert!(
        !bodies[1].contains(&tail),
        "one 73-line window must not already contain the end of the file"
    );
    // The defect: the answer the model got did not say how to continue, so the model had
    // nothing to follow. The pointer has to be inside the text the model was sent.
    assert!(
        bodies[1].contains("continue with fs.read startLine="),
        "the tool answer must tell the model where the rest of the file starts: the model          only ever sees this text, and without the pointer the second window is unreachable"
    );
    assert!(
        bodies.len() >= 3,
        "one window plus one continuation is at least three requests, got {}",
        bodies.len()
    );
    let second = bodies
        .iter()
        .position(|body| body.contains(&tail))
        .expect("the second window must reach the model");
    assert!(
        second >= 2,
        "the second window may only arrive after the continuation call"
    );
}

// ---------------------------------------------------------------------------
// B12 / F14: an image a tool read mid-turn becomes an image block
// ---------------------------------------------------------------------------

/// A real 1×1 PNG: the bytes the image block must carry.
const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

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

#[tokio::test(flavor = "multi_thread")]
async fn an_image_a_tool_read_mid_turn_is_an_image_block_on_the_wire() {
    let root = temp_root("image");
    let workspace = root.join("workspace");
    // Written *after* the turn starts is what the scenario needs, but a file the tool can
    // reach is enough: what matters is that the image was not part of the submission.
    std::fs::write(workspace.join("chart.png"), PNG).expect("image on disk");

    let reply: Reply = Arc::new(|index: usize, _body: &str| match index {
        0 => tool_call_body("fs_read", &json!({"path": "chart.png"})),
        _ => final_text_body("I looked at the chart."),
    });
    let endpoint = Endpoint::start(reply).await;
    let limits = ModelLimits::declared(131_072, 8_192).expect("limits");
    let capabilities = ModelCapabilities::declared(
        limits,
        CapabilityState::Supported,
        CapabilityState::Supported,
        CapabilityState::Supported,
    );
    let harness = harness_with(&root, endpoint.provider(limits, capabilities));

    run_turn(&harness, 1, "look at chart.png and tell me what it shows").await;

    let bodies = endpoint.bodies();
    assert!(
        bodies.len() >= 2,
        "the tool round must produce a second request"
    );
    let data_url = format!("data:image/png;base64,{}", base64(PNG));
    // The submission carried no image: the first request must not have one.
    assert!(
        !bodies[0].contains("image_url"),
        "the submission carried no image, so the first request cannot either"
    );
    // The tool read it, and only then does an image block appear.
    let block = bodies
        .iter()
        .position(|body| body.contains("image_url") && body.contains(&data_url))
        .expect("the image the tool read must travel as a real image part");
    assert!(
        block >= 1,
        "the image block may only appear after the tool that read it"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn an_image_the_model_cannot_take_is_stated_and_never_looks_like_vision() {
    let root = temp_root("image-unsupported");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("chart.png"), PNG).expect("image on disk");

    let reply: Reply = Arc::new(|index: usize, _body: &str| match index {
        0 => tool_call_body("fs_read", &json!({"path": "chart.png"})),
        _ => final_text_body("I could not look at the chart."),
    });
    let endpoint = Endpoint::start(reply).await;
    let limits = ModelLimits::declared(131_072, 8_192).expect("limits");
    let capabilities = ModelCapabilities::declared(
        limits,
        CapabilityState::Unsupported,
        CapabilityState::Supported,
        CapabilityState::Unknown,
    );
    let harness = harness_with(&root, endpoint.provider(limits, capabilities));

    run_turn(&harness, 1, "look at chart.png and tell me what it shows").await;

    let bodies = endpoint.bodies();
    assert!(
        bodies.len() >= 2,
        "the tool round must produce a second request"
    );
    // Nothing visual travelled: a declared refusal is not a downgrade that "still counts".
    for (index, body) in bodies.iter().enumerate() {
        assert!(
            !body.contains("image_url"),
            "request {index} must carry no image part when the model was declared unable              to accept images"
        );
    }
    // And the model is told, in its own sentence, that the picture did not arrive.
    let told = bodies
        .iter()
        .any(|body| body.contains("a tool read during this turn were not transmitted"));
    assert!(
        told,
        "the model must be told the tool's picture was not transmitted, not left to assume          it saw one"
    );
    // The tool's own answer states what was read (the file and its digest) instead of
    // passing the bytes off as text.
    let digests = bodies
        .iter()
        .any(|body| body.contains("sha256 of the file"));
    assert!(
        digests,
        "the tool's answer must name the file's own digest, so 'read' and 'seen' stay apart"
    );
}

// ---------------------------------------------------------------------------
// X12 / B13: a plan whose items are all completed is the model's claim
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_plan_marked_all_completed_does_not_complete_the_turn() {
    let root = temp_root("plan");
    let reply: Reply = Arc::new(|index: usize, _body: &str| match index {
        0 => tool_call_body(
            "plan_update",
            &json!({"items": [
                {"id": "1", "text": "collect the figures", "status": "completed"},
                {"id": "2", "text": "write the report", "status": "completed"}
            ]}),
        ),
        _ => final_text_body("every step of my plan is done"),
    });
    let endpoint = Endpoint::start(reply).await;
    let limits = ModelLimits::declared(131_072, 8_192).expect("limits");
    let harness = harness_with(
        &root,
        endpoint.provider(limits, ModelCapabilities::from_limits(limits)),
    );

    run_turn(
        &harness,
        1,
        "do the two steps and tell me when you are done",
    )
    .await;

    let events = harness
        .store()
        .read_events(SESSION, BRANCH, 1, 500)
        .expect("read the branch");
    // The plan really was recorded, and it really says "all completed".
    let plan_result = events
        .iter()
        .find(|event| {
            event.category == Category::ToolResult
                && event
                    .payload
                    .get("summary")
                    .and_then(Value::as_str)
                    .map(|summary| summary.contains("completion basis: model_claim"))
                    .unwrap_or(false)
        })
        .expect("the plan's own answer must state its completion basis");
    let plan_summary = plan_result
        .payload
        .get("summary")
        .and_then(Value::as_str)
        .unwrap_or_default();
    assert!(
        plan_summary.contains("not a verification") || plan_summary.contains("claim"),
        "the plan answer must say a completed item is a claim, not a verification: {plan_summary:?}"
    );
    // No verification evidence was produced by any of it.
    assert!(
        !events
            .iter()
            .any(|event| event.category == Category::VerificationEvidence),
        "marking plan items completed cannot manufacture verification evidence"
    );
    // And the turn is not `completed`: that state is closed to `completed_verified`, which
    // is a verifier's verdict, not the model's opinion of its own work.
    let terminal = events
        .iter()
        .rev()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the turn writes a terminal");
    let state = terminal
        .payload
        .get("terminalState")
        .and_then(Value::as_str)
        .unwrap_or_default();
    assert_ne!(
        state, "completed",
        "a turn whose only completion statement was a plan with every item marked          completed must not reach {state:?}"
    );
    let codes: Vec<String> = terminal
        .payload
        .get("reasonCodes")
        .and_then(Value::as_array)
        .map(|codes| {
            codes
                .iter()
                .filter_map(|code| code.get("code").and_then(Value::as_str))
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    assert!(
        !codes.iter().any(|code| code == "completed_verified"),
        "the terminal must not carry completed_verified (codes: {codes:?})"
    );
}
