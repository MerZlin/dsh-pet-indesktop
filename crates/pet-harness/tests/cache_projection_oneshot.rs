//! The one-shot verb (`pet-harness run`) and the durable cache evidence it has to leave.
//!
//! `eval/lanes/real` measures real provider caching by joining three things: the bytes the endpoint
//! received, the usage row the loop booked, and the **durable** `context_projection` — the epoch a
//! request was sent under, the structured prefix, and the guard's assertion about it. The third one
//! is the only one that can be read after the process is gone, so it is the only one a restart can
//! compare its first request against (`baselineSource=durable`).
//!
//! The cache matrix drives the **one-shot** path, and its own blocker list records that this path
//! left no `context_projection`: the durable baseline could not be verified for any real cell, and
//! a claim that the prefix was asserted on this path had nothing behind it. This file pins the
//! evidence instead of the claim:
//!
//! | what | test |
//! |---|---|
//! | a real `run` against a loopback endpoint leaves a projection per dispatched request, whose epoch is the usage row's epoch | `a_one_shot_run_leaves_the_projection_its_usage_row_was_booked_under` |
//! | a second process's first request compares against the log (`durable`) instead of starting blank, and the epoch stays open until the domain moves | `a_restart_compares_against_the_durable_baseline_it_left` |
//! | a run that never dispatches writes no projection at all | `a_refused_run_writes_no_projection` |
//!
//! The CLI is the real binary (`CARGO_BIN_EXE_pet-harness`) and the endpoint is a real socket, so
//! what is proved here is the wiring the evaluation actually uses, not an in-process call to the
//! same functions.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:oneshot-cache";
const BRANCH: &str = "branch:main";
const PROFILE: &str = "profile:local";

const API_KEY_ENV: &str = "PET_ONESHOT_LOOPBACK_KEY";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-oneshot-cache-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

// ---------------------------------------------------------------------------
// a loopback endpoint that answers like an OpenAI-compatible server
// ---------------------------------------------------------------------------

/// One HTTP endpoint on `127.0.0.1`, answering every request with the same streamed answer.
///
/// A real socket on purpose: the row this file is about is written by the loop **after the wire
/// took the request**, so a test that never opened a socket could not tell "the request was
/// dispatched" from "the request was assembled".
struct Loopback {
    base_url: String,
    requests: Arc<AtomicUsize>,
    /// Every request body the endpoint received, in order — the wire half of the A/B.
    bodies: Arc<Mutex<Vec<Value>>>,
}

impl Loopback {
    fn start(answer: &'static str) -> Loopback {
        Loopback::sequence(vec![text_stream(answer)])
    }

    /// A scripted endpoint: request *n* is answered with `bodies[n]`, and a request past the end
    /// is answered with the last body (a conversation that goes on gets the same final answer).
    fn sequence(bodies: Vec<String>) -> Loopback {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let address = listener.local_addr().expect("loopback address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counted = Arc::clone(&requests);
        let seen: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&seen);
        let script = Arc::new(bodies);
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { return };
                let (mut stream, body) = read_request(stream);
                let index = counted.fetch_add(1, Ordering::SeqCst);
                // The body is recorded: the message order on the wire is what the A/B compares,
                // and a test that reconstructed it from the request builder would be comparing
                // its own assumption.
                recorded
                    .lock()
                    .expect("bodies")
                    .push(serde_json::from_str(&body).unwrap_or(Value::Null));
                let payload = script
                    .get(index)
                    .or_else(|| script.last())
                    .cloned()
                    .unwrap_or_default();
                let response = format!(
                    "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{payload}",
                    payload.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.flush();
            }
        });
        Loopback {
            base_url: format!("http://{address}/v1"),
            requests,
            bodies: seen,
        }
    }

    fn request_count(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    /// The messages of every request, as the endpoint received them.
    fn messages(&self) -> Vec<Vec<Value>> {
        self.bodies
            .lock()
            .expect("bodies")
            .iter()
            .map(|body| {
                body.get("messages")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default()
            })
            .collect()
    }
}

/// Reads one HTTP request (head plus declared body) so the client is never left mid-send.
fn read_request(mut stream: TcpStream) -> (TcpStream, String) {
    let mut buffer: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return (stream, String::new()),
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if buffer.len() > 8 * 1024 * 1024 {
            return (stream, String::new());
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    let body = String::from_utf8_lossy(&buffer[head_end..]).to_string();
    (stream, body)
}

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

fn text_stream(answer: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-oneshot",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": answer},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 120, "completion_tokens": 6, "total_tokens": 126},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

// ---------------------------------------------------------------------------
// the real CLI
// ---------------------------------------------------------------------------

fn write_task(root: &Path, label: &str, text: &str, submission: Option<&str>) -> PathBuf {
    let mut submission_json = json!({
        "text": text,
        "sessionId": SESSION,
        "branchId": BRANCH,
    });
    if let Some(id) = submission {
        submission_json["submissionId"] = json!(id);
    }
    let path = root.join(format!("task-{label}.json"));
    std::fs::write(
        &path,
        serde_json::to_string_pretty(&submission_json).expect("task json"),
    )
    .expect("write task");
    path
}

/// One `pet-harness run`, with every fact it needs stated on the command line so the launch never
/// asks the endpoint for its model facts (`--context-window`/`--max-output-tokens` are declared).
fn run_once(root: &Path, endpoint: &str, task: &Path) -> Output {
    run_once_with(root, endpoint, task, 2)
}

/// The same launch with the work-request ceiling stated: a turn that takes a tool round spends
/// two of them before it can answer, and a ceiling of two stops it at the wrap-up.
fn run_once_with(root: &Path, endpoint: &str, task: &Path, max_requests: u32) -> Output {
    let mut command = Command::new(binary());
    command
        .arg("run")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(PROFILE)
        .arg("--provider")
        .arg("openai")
        .arg("--model")
        .arg("loopback-model")
        .arg("--base-url")
        .arg(endpoint)
        .arg("--api-key-env")
        .arg(API_KEY_ENV)
        .arg("--context-window")
        .arg("32768")
        .arg("--max-output-tokens")
        .arg("4096")
        .arg("--max-requests")
        .arg(max_requests.to_string())
        .arg("--approval")
        .arg("allow")
        .arg("--task")
        .arg(task);
    command
        .env(API_KEY_ENV, "not-a-real-key")
        // The endpoint above is a stub that answers anything; no other environment may reach it.
        .output()
        .expect("run pet-harness")
}

/// The summary a finished one-shot run printed, with its exit code checked against what the turn
/// said it did.
///
/// `5` is a real run: `delivered_unverified` (the answer was delivered and nothing judged it) has
/// its own exit code on purpose, and a task in this file declares no criterion.
fn one_shot_ran(output: &Output, what: &str) -> Value {
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    let code = output.status.code();
    assert!(
        matches!(code, Some(0) | Some(5)),
        "{what} did not finish: exit {code:?}\n{stdout}\n{stderr}"
    );
    let summary: Value = serde_json::from_str(&stdout)
        .unwrap_or_else(|error| panic!("{what} printed no summary: {error}\n{stdout}\n{stderr}"));
    assert!(
        summary["modelCalls"].as_u64().unwrap_or_default() >= 1,
        "{what} made no model call: {summary}"
    );
    summary
}

/// The store as a reader: `Store::open` on the same root, after the one-shot process exited.
fn read_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        PROFILE,
        "instance:oneshot-reader",
        1,
    ))
    .expect("the store a finished run left behind still opens")
}

/// Every `context_projection` the conversation recorded, in sequence order.
fn projections(store: &Store) -> Vec<Value> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::ContextProjection)
        .map(|event| event.payload)
        .collect()
}

/// The usage rows of a **round**, which are the requests a projection belongs to.
///
/// A finalization or a summary is a different request: it attaches no tool table and is booked
/// under an epoch of its own, so it must not be used to check what the round was booked under.
fn round_rows(usages: &[Value]) -> Vec<Value> {
    usages
        .iter()
        .filter(|usage| {
            !matches!(
                usage["requestKind"].as_str(),
                Some("finalization") | Some("summary") | Some("compaction")
            )
        })
        .cloned()
        .collect()
}

/// Every booked usage row of the conversation, in sequence order.
fn usage_rows(store: &Store) -> Vec<Value> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::ModelMessage)
        .filter_map(|event| event.payload.get("usage").cloned())
        .collect()
}

// ---------------------------------------------------------------------------
// 1. a dispatched one-shot request leaves its projection
// ---------------------------------------------------------------------------

/// The gap the cache matrix recorded as `no-durable-prefix-assertion-in-one-shot-run`: the
/// one-shot verb dispatched, booked usage — and left no durable prefix fact at all.
///
/// What this pins, in the order a cache measurement needs it: the projection exists, it names the
/// same epoch the usage row was booked under, it states the structured prefix and its identity,
/// and it says where its comparison point came from (`none` — this is the conversation's first
/// request, and "nobody compared it" must not read like "it matched").
#[test]
fn a_one_shot_run_leaves_the_projection_its_usage_row_was_booked_under() {
    let root = temp_root("dispatched");
    let endpoint = Loopback::start("the answer");
    let task = write_task(&root, "first", "把这句话答完", None);
    let output = run_once(&root, &endpoint.base_url, &task);
    one_shot_ran(&output, "the first one-shot run");
    assert_eq!(endpoint.request_count(), 1, "one request, one answer");

    let store = read_store(&root);
    let projections = projections(&store);
    assert!(
        !projections.is_empty(),
        "a dispatched request left no durable projection at all"
    );
    let projection = &projections[0];
    let epoch = projection["epochId"]
        .as_str()
        .expect("the record names its epoch");
    assert!(epoch.starts_with("epoch:"), "{projection}");
    let identity = &projection["projection"]["epochIdentity"];
    assert_eq!(identity["sessionId"], json!(SESSION), "{projection}");
    assert_eq!(identity["branchId"], json!(BRANCH), "{projection}");
    assert_eq!(identity["model"], json!("loopback-model"), "{projection}");
    assert!(
        projection["projection"]["prefixDigest"]
            .as_str()
            .is_some_and(|digest| digest.starts_with("sha256:")),
        "the structured prefix has to be stated, not implied: {projection}"
    );
    assert_eq!(
        projection["baselineSource"],
        json!("none"),
        "the conversation's first request has nobody to compare against, and says so instead of \
         claiming a clean prefix: {projection}"
    );
    assert!(
        projection["assertion"].is_null(),
        "no comparison was made, so no verdict may be recorded: {projection}"
    );

    // The row the loop booked and the record it left describe one request.
    let usages = usage_rows(&store);
    let rounds = round_rows(&usages);
    assert_eq!(rounds.len(), 1, "one round was dispatched: {usages:?}");
    assert_eq!(
        rounds[0]["epochId"],
        json!(epoch),
        "the usage row and the projection must name one epoch: {usages:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. a restart compares against the log, and the epoch stays open
// ---------------------------------------------------------------------------

/// The durable half: the second process has no memory of the first, so its first request can only
/// be compared against the log. That comparison is what `baselineSource=durable` means, and the
/// legal append has to keep the epoch — otherwise every restart would open a new cache domain and
/// a hit rate measured across it would be an artifact of restarting.
#[test]
fn a_restart_compares_against_the_durable_baseline_it_left() {
    let root = temp_root("restart");
    let endpoint = Loopback::start("the answer");
    let first = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "one", "第一回合", None),
    );
    one_shot_ran(&first, "the first run");
    let second = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "two", "第二回合", None),
    );
    one_shot_ran(&second, "the second run");
    assert_eq!(endpoint.request_count(), 2, "two runs, two real requests");

    let store = read_store(&root);
    let projections = projections(&store);
    assert!(
        projections.len() >= 2,
        "each run has to leave its own record: {projections:?}"
    );
    let first_record = &projections[0];
    assert!(
        projections
            .iter()
            .skip(1)
            .all(|record| record["baselineSource"] == json!("durable")),
        "every request after the first turn is compared against the log, and this run is a          fresh process: {projections:?}"
    );
    let second_record = &projections[1];
    assert_eq!(first_record["baselineSource"], json!("none"));
    assert_eq!(
        second_record["baselineSource"],
        json!("durable"),
        "a fresh process can only have the log as its comparison point: {second_record}"
    );
    assert_eq!(
        first_record["epochId"], second_record["epochId"],
        "a legal append on the same endpoint is the same cache domain"
    );
    let assertion = &second_record["assertion"];
    assert_eq!(
        assertion["verdict"],
        json!("ok"),
        "the prefix was extended, and the guard has to say so: {second_record}"
    );
    assert_eq!(
        assertion["epochRelation"],
        json!("same_epoch"),
        "{second_record}"
    );

    // The comparison has real content and per-record agreement — not `comparedMessages: 0` next to
    // `isPrefix: true`, which is what the real matrix recorded before this batch
    // (`REAL-CACHE-REPORT-2026-11-23.md` §7.5.2).
    let comparison = &assertion["comparison"]["messagePrefix"];
    assert_eq!(
        comparison["isPrefix"],
        json!(true),
        "a legal append on the same endpoint: {assertion:#?}"
    );
    let compared = comparison["comparedMessages"]
        .as_u64()
        .expect("the record says how many it compared");
    assert!(
        compared > 0,
        "a clean prefix over zero records is a true statement about nothing: {assertion:#?}"
    );
    let first_records = first_record["projection"]["prefixRecords"]
        .as_array()
        .expect("records");
    let second_records = second_record["projection"]["prefixRecords"]
        .as_array()
        .expect("records");
    assert_eq!(
        compared as usize,
        first_records.len(),
        "every record the first request carried was compared"
    );
    assert!(
        second_records.len() > first_records.len(),
        "the second turn appended the first turn's assistant answer and its own ask: {:?} -> {:?}",
        first_records.len(),
        second_records.len()
    );
    for (index, earlier) in first_records.iter().enumerate() {
        assert_eq!(
            earlier, &second_records[index],
            "record {index} is the same record in the same place: {earlier:#?} vs {:#?}",
            second_records[index]
        );
    }
    // The summary is part of the stable head, and this conversation has none: the record says so
    // instead of implying one was compared.
    assert!(
        second_record["projection"]["summaryDigest"].is_null(),
        "no cut has been made in this conversation: {second_record}"
    );
    assert_eq!(
        second_record["projection"]["systemPromptDigest"],
        first_record["projection"]["systemPromptDigest"],
        "the system prompt did not move"
    );

    // The epoch record a reader rebuilds from the log — no second table — stays open while the
    // domain has not moved.
    let epochs = store.cache_epochs(SESSION, BRANCH).expect("epochs");
    assert_eq!(epochs.len(), 1, "one domain, one record: {epochs:?}");
    assert_eq!(
        epochs[0].epoch_id,
        second_record["epochId"].as_str().expect("epoch id")
    );
    assert_eq!(epochs[0].profile_id, PROFILE);
    assert!(
        epochs[0].closed_at.is_none(),
        "the domain never moved, so the epoch is still open: {:?}",
        epochs[0]
    );
    assert!(epochs[0].invalidation.is_none(), "{:?}", epochs[0]);
    let _ = std::fs::remove_dir_all(&root);
}

/// Appends a `context_projection` event that states what `mutate` makes of the last one, and
/// publishes it.
///
/// This is how the two "cannot be produced by a healthy writer" cases are built **through the
/// store's own API** rather than by editing a row: `append_events` validates the payload and
/// signs the row, and `publish_through` makes it visible, so what the next process reads is a real
/// durable record, not a corrupted file. The publish is not optional: a record is invisible to
/// every reader until it is published (invariant 2), and the baseline a restart compares against
/// is read through that same visibility, so an unpublished rewrite would leave the next run
/// comparing against the record it meant to replace.
///
/// A legacy projection (`prefixRecords: []`) is what an older writer left; a doctored one (a
/// record whose digest says something the history does not) is what a foreign writer would have
/// to produce.
fn append_rewritten_projection(root: &Path, mutate: impl FnOnce(&mut Value)) {
    let store = read_store(root);
    let last = projections(&store).pop().expect("a projection to rewrite");
    let mut payload = last.clone();
    let projection = payload
        .get_mut("projection")
        .expect("the record carries a projection");
    assert!(projection.is_object(), "the projection is an object");
    mutate(projection);
    let identity = pet_kernel::Identity::new(
        PROFILE,
        "instance:oneshot-reader",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:oneshot-rewrite");
    let written = store
        .append_events(vec![pet_store::NewEvent::new(
            format!(
                "event:oneshot-rewrite-{}",
                pet_kernel::time::now_epoch_millis()
            ),
            Category::ContextProjection,
            &identity,
            payload,
        )])
        .expect("the store accepts the record it wrote itself");
    let rewritten = written
        .first()
        .expect("append_events returns the record it wrote")
        .sequence;
    // Both halves of the fact the next run depends on, asserted here so a fixture that stops
    // reaching the guard says so itself instead of looking like a guard failure: before the
    // publish the record is not a baseline (invariant 2), and after it, it must be the one.
    assert_ne!(
        store
            .latest_context_projection(SESSION, BRANCH)
            .expect("read the durable baseline")
            .map(|record| record.sequence),
        Some(rewritten),
        "an unpublished projection is not a durable baseline: the next process would compare \
         against the record this one replaced"
    );
    store
        .publish_through(SESSION, BRANCH, rewritten)
        .expect("the rewrite is published before the next run reads it");
    assert_eq!(
        store
            .latest_context_projection(SESSION, BRANCH)
            .expect("read the durable baseline")
            .map(|record| record.sequence),
        Some(rewritten),
        "the rewritten projection has to be the baseline the next run reads"
    );
}

// ---------------------------------------------------------------------------
// 3. nothing dispatched, nothing recorded
// ---------------------------------------------------------------------------

/// The other half of the same rule: a run that stops **before** the first dispatch has nothing to
/// say about a prefix, and must not leave a record that would let a later reader believe a request
/// went out.
///
/// The refusal used here is the store's own (the same `submissionId` twice), so it happens before
/// any request could be built — which is exactly the boundary being pinned.
#[test]
fn a_refused_run_writes_no_projection() {
    let root = temp_root("refused");
    let endpoint = Loopback::start("the answer");
    let task = write_task(
        &root,
        "same-id",
        "同一个提交",
        Some("submission:oneshot-fixed"),
    );
    let first = run_once(&root, &endpoint.base_url, &task);
    one_shot_ran(&first, "the first run");
    let (before_projections, before_usages) = {
        // The reader holds the store's single-writer lease, so it is dropped before the next
        // process opens the same store: this test is about the second run, not about leases.
        let store = read_store(&root);
        assert_eq!(
            round_rows(&usage_rows(&store)).len(),
            1,
            "the first run dispatched once"
        );
        (projections(&store).len(), usage_rows(&store).len())
    };
    assert_eq!(before_projections, 1, "the first run left one record");

    let second = run_once(&root, &endpoint.base_url, &task);
    assert!(
        !second.status.success(),
        "a submission id may be admitted once: {}",
        String::from_utf8_lossy(&second.stdout)
    );
    assert!(
        String::from_utf8_lossy(&second.stderr).contains("submission_conflict"),
        "the refusal has to name itself: {}",
        String::from_utf8_lossy(&second.stderr)
    );
    assert_eq!(
        endpoint.request_count(),
        1,
        "the refused run still dialled the endpoint"
    );
    let after_second = read_store(&root);
    assert_eq!(
        projections(&after_second).len(),
        before_projections,
        "a run that never dispatched wrote a prefix record it cannot back with a request"
    );
    assert_eq!(
        usage_rows(&after_second).len(),
        before_usages,
        "and booked no usage either"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. a reference with nothing in it is not a pass, and a rewritten record is caught
// ---------------------------------------------------------------------------

/// A legacy durable record — written before the record list covered the request, so it carries
/// none — must not be read as a verified append.
///
/// This is the exact shape the real matrix found: `prefixRecords: []`, `comparedMessages: 0`,
/// `isPrefix: true`, `verdict: ok`. The verdict is now `not_verified`, the message-level claim is
/// absent, and the epoch is untouched: "we could not compare" is neither a pass nor a new cache
/// domain.
#[test]
fn a_legacy_reference_with_no_records_is_not_verified() {
    let root = temp_root("legacy-empty");
    let endpoint = Loopback::start("the answer");
    let first = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "one", "第一回合", None),
    );
    one_shot_ran(&first, "the first run");

    // What an older writer left behind: no records at all.
    append_rewritten_projection(&root, |projection| {
        projection["prefixRecords"] = json!([]);
    });
    let epoch_before = {
        let store = read_store(&root);
        projections(&store)
            .last()
            .and_then(|record| record["epochId"].as_str().map(str::to_string))
            .expect("an epoch id")
    };

    let second = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "two", "第二回合", None),
    );
    one_shot_ran(&second, "the second run");

    let store = read_store(&root);
    let projections = projections(&store);
    let record = projections.last().expect("the second run's record");
    assert_eq!(
        record["baselineSource"],
        json!("durable"),
        "the record was read: this is a comparison, not an absence of one: {record}"
    );
    let assertion = &record["assertion"];
    assert_eq!(
        assertion["verdict"],
        json!("not_verified"),
        "zero records compared is not a passing comparison: {assertion:#?}"
    );
    assert!(
        assertion["comparison"]["messagePrefix"].is_null(),
        "nothing was compared, so no message-level claim may be made: {assertion:#?}"
    );
    assert!(
        assertion["violations"]
            .as_array()
            .is_some_and(Vec::is_empty),
        "nothing was found wrong either: {assertion:#?}"
    );
    assert!(
        assertion["cacheLoss"].is_null(),
        "no switch was named, because none was established: {assertion:#?}"
    );
    assert_eq!(
        record["epochId"],
        json!(epoch_before),
        "an unverified comparison does not open a new cache domain"
    );
    let epochs = store.cache_epochs(SESSION, BRANCH).expect("epochs");
    assert_eq!(epochs.len(), 1, "one domain: {epochs:?}");
    let _ = std::fs::remove_dir_all(&root);
}

/// A record that says something the history does not is a replaced prefix: the guard must report it
/// and open a new domain, not compare the rest and call it a clean append.
///
/// **The history here has a single record**, so this is the `records[0]` case and nothing more — a
/// guard that compared only the first record would pass it. The genuinely middle (`records[1]` of
/// four) and tail (`records[3]` of four) cases are the two tests below, added after the P2 review
/// pointed out that "middle" and "first" were the same position here.
#[test]
fn a_rewritten_middle_record_is_caught_by_the_next_run() {
    let root = temp_root("tampered");
    let endpoint = Loopback::start("the answer");
    let first = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "one", "第一回合", None),
    );
    one_shot_ran(&first, "the first run");
    let epoch_before = {
        let store = read_store(&root);
        projections(&store)
            .last()
            .and_then(|record| record["epochId"].as_str().map(str::to_string))
            .expect("an epoch id")
    };

    // The same id, different bytes: what a foreign writer (or a truncated-and-rebuilt history)
    // would leave if it rewrote a record instead of appending one.
    append_rewritten_projection(&root, |projection| {
        let records = projection["prefixRecords"].as_array_mut().expect("records");
        assert_eq!(records.len(), 1, "the first turn sent one message");
        let rewritten = "sha256:".to_string() + &"0".repeat(64);
        records[0]["messageDigest"] = json!(rewritten);
    });

    let second = run_once(
        &root,
        &endpoint.base_url,
        &write_task(&root, "two", "第二回合", None),
    );
    one_shot_ran(&second, "the second run");

    let store = read_store(&root);
    let projections = projections(&store);
    let record = projections.last().expect("the second run's record");
    let assertion = &record["assertion"];
    assert_eq!(
        assertion["verdict"],
        json!("violation"),
        "a rewritten record under an unchanged identity is the defect the guard names: {assertion:#?}"
    );
    assert_eq!(
        assertion["epochRelation"],
        json!("cross_epoch"),
        "the drift opens a domain of its own: {assertion:#?}"
    );
    assert_eq!(
        assertion["cacheLoss"]["reason"],
        json!("content_drift"),
        "and the loss is recorded, not silent (rule E4): {assertion:#?}"
    );
    assert_ne!(
        record["epochId"],
        json!(epoch_before),
        "the request is sent, but not under the domain it broke: {record}"
    );
    let violations = assertion["violations"].as_array().expect("violations");
    assert_eq!(violations.len(), 1, "{assertion:#?}");
    assert_eq!(violations[0]["ruleId"], json!("S2"));
    let epochs = store.cache_epochs(SESSION, BRANCH).expect("epochs");
    assert_eq!(
        epochs.len(),
        2,
        "the old epoch is closed and a new one is open: {epochs:?}"
    );
    assert_eq!(
        epochs
            .iter()
            .filter(|epoch| epoch.closed_at.is_none())
            .count(),
        1,
        "exactly one epoch is open: {epochs:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A first run whose **last** durable projection carries at least three records.
///
/// One tool round is two requests and four conversation records — the ask, the assistant message
/// that asks for the tool, the call inside it, and the answer — so the projection a second
/// process reads is long enough to have a real middle. That is the shape the P2 review asked for:
/// the earlier tamper test had a single record, so "middle" and "first" were the same position.
fn seed_tool_round_run(root: &Path, endpoint: &Loopback) -> String {
    std::fs::write(root.join("workspace").join("input.txt"), "the file body").expect("seed");
    let output = run_once_with(
        root,
        &endpoint.base_url,
        &write_task(root, "seed", "先读一次 input.txt 再回答", None),
        4,
    );
    one_shot_ran(&output, "the seeding run");
    let store = read_store(root);
    let records = projections(&store)
        .last()
        .and_then(|record| record["projection"]["prefixRecords"].as_array().cloned())
        .expect("the seeding run left a projection with records");
    assert!(
        records.len() >= 3,
        "the seeding run has to leave a history with a middle: {records:#?}"
    );
    projections(&store)
        .last()
        .and_then(|record| record["epochId"].as_str().map(str::to_string))
        .expect("an epoch id")
}

/// The durable side of a rewritten record **in the middle**: not the first record, not the last.
///
/// The P2 review of the previous batch found the tamper test only ever rewrote `records[0]` — with
/// one record in the history, "middle" and "first" were the same position, so the test would have
/// passed even if the guard only compared the first record. This one starts from a history of four
/// records, rewrites the second, and pins both the verdict and *which* record the guard names.
fn rewritten_record_is_caught(
    root: &Path,
    endpoint: &Loopback,
    pick: impl Fn(usize) -> usize,
    label: &str,
) {
    let epoch_before = seed_tool_round_run(root, endpoint);
    let prior_len = {
        let store = read_store(root);
        projections(&store)
            .last()
            .and_then(|record| {
                record["projection"]["prefixRecords"]
                    .as_array()
                    .map(Vec::len)
            })
            .expect("records")
    };
    let index = pick(prior_len);
    assert!(
        index < prior_len,
        "{label}: the history is {prior_len} records long, so index {index} does not exist"
    );

    // The same id, different bytes: what a foreign writer (or a truncated-and-rebuilt history)
    // leaves when it rewrites a record instead of appending one.
    append_rewritten_projection(root, |projection| {
        let records = projection["prefixRecords"].as_array_mut().expect("records");
        assert_eq!(
            records.len(),
            prior_len,
            "{label}: the record list did not change length"
        );
        let rewritten = "sha256:".to_string() + &"0".repeat(64);
        assert_ne!(
            records[index]["messageDigest"],
            json!(rewritten),
            "{label}: the rewrite has to be a change"
        );
        records[index]["messageDigest"] = json!(rewritten);
    });

    let second = run_once(
        root,
        &endpoint.base_url,
        &write_task(root, "after", "第二回合", None),
    );
    one_shot_ran(&second, "the run after the rewrite");

    let store = read_store(root);
    let projections = projections(&store);
    let record = projections.last().expect("the run's record");
    let assertion = &record["assertion"];
    assert_ne!(
        assertion["verdict"],
        json!("ok"),
        "{label}: a rewritten record may never be reported as a clean prefix: {assertion:#?}"
    );
    assert_eq!(
        assertion["verdict"],
        json!("violation"),
        "{label}: the guard names the defect: {assertion:#?}"
    );
    assert_eq!(
        assertion["epochRelation"],
        json!("cross_epoch"),
        "{label}: the drift opens a domain of its own: {assertion:#?}"
    );
    assert_eq!(
        assertion["cacheLoss"]["reason"],
        json!("content_drift"),
        "{label}: the loss is recorded, not silent (rule E4): {assertion:#?}"
    );
    assert!(
        assertion["comparison"]["messagePrefix"].is_null(),
        "{label}: rule S4 forbids a message claim across the domain it just opened: {assertion:#?}"
    );
    let violations = assertion["violations"].as_array().expect("violations");
    assert_eq!(violations.len(), 1, "{label}: {assertion:#?}");
    assert_eq!(
        violations[0]["ruleId"],
        json!("S2"),
        "{label}: {assertion:#?}"
    );
    let detail = violations[0]["detail"]
        .as_str()
        .expect("the violation names the record");
    assert!(
        detail.contains(&format!("record {index}")),
        "{label}: the guard has to name record {index} — the position that was rewritten —          and not some other one: {detail}"
    );
    assert_ne!(
        record["epochId"],
        json!(epoch_before),
        "{label}: the request is sent, but not under the domain it broke: {record}"
    );
    let epochs = store.cache_epochs(SESSION, BRANCH).expect("epochs");
    assert_eq!(
        epochs.len(),
        2,
        "{label}: the old epoch is closed and a new one is open: {epochs:?}"
    );
    assert_eq!(
        epochs
            .iter()
            .filter(|epoch| epoch.closed_at.is_none())
            .count(),
        1,
        "{label}: exactly one epoch is open: {epochs:?}"
    );
}

/// A record **in the middle** of a four-record history (index 1 of 0..=3) is caught: the guard
/// does not stop at the first record, and it does not compare only the fold.
#[test]
fn a_rewritten_middle_record_of_a_long_history_is_caught_by_the_next_run() {
    let root = temp_root("tampered-middle");
    let endpoint = Loopback::sequence(vec![
        tool_call_stream("fs_read", json!({"path": "input.txt"})),
        text_stream("the answer after reading"),
    ]);
    rewritten_record_is_caught(
        &root,
        &endpoint,
        |len| {
            let index = 1;
            assert!(
                0 < index && index + 1 < len,
                "the rewritten record has to be a real middle of {len}: index {index} is not"
            );
            index
        },
        "middle",
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The **last** record of the same history (index 3) is caught too: the other end of the range,
/// so the middle case above cannot be passing because the guard only looks at the tail.
#[test]
fn a_rewritten_tail_record_of_a_long_history_is_caught_by_the_next_run() {
    let root = temp_root("tampered-tail");
    let endpoint = Loopback::sequence(vec![
        tool_call_stream("fs_read", json!({"path": "input.txt"})),
        text_stream("the answer after reading"),
    ]);
    rewritten_record_is_caught(
        &root,
        &endpoint,
        |len| {
            let index = len - 1;
            assert!(
                index > 0 && index + 1 == len,
                "the rewritten record has to be the last of {len}: index {index} is not"
            );
            index
        },
        "tail",
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 5. A/B: what a tool round actually does to the message order
// ---------------------------------------------------------------------------

/// One SSE chunk carrying a tool call, then the finish chunk. The wire names are the underscored
/// spelling the adapter maps back to `fs.read`.
fn tool_call_stream(tool: &str, arguments: Value) -> String {
    let call = json!({
        "id": "chatcmpl-call-1",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_oneshot_1",
                "type": "function",
                "function": {"name": tool, "arguments": arguments.to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-call-1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 12, "total_tokens": 132},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

/// **A/B, from the wire**: a legal tool round inside one turn only *appends*.
///
/// The review of the real matrix read the per-round `extends: false` (common 2/2 → 4/5 → 6/7) as
/// the current user request being moved to the end. The trace says otherwise, and this test is the
/// trace: the canonical user message keeps index 1 with identical bytes in every request of the
/// turn, and the round appends exactly `[assistant(tool_calls), tool(result)]` after it.
///
/// What really breaks the byte prefix on the real runs is the per-request block the loop appends
/// *after* assembly (a child's result, the coordinates of children in flight): next round's copy
/// sits after whatever the conversation grew by, so the wire's common prefix ends where the
/// previous block began — 36–119 tokens of tail. That block is stated as `injected` beside the
/// records and never compared, which is why the durable record extends while the wire does not.
/// A turn with no children carries no such block, so here the wire is a strict prefix too.
#[test]
fn a_legal_tool_round_only_appends_and_never_moves_the_user_request() {
    let root = temp_root("tool-round");
    std::fs::write(root.join("workspace").join("input.txt"), "the file body").expect("seed");
    let endpoint = Loopback::sequence(vec![
        tool_call_stream("fs_read", json!({"path": "input.txt"})),
        text_stream("the answer after reading"),
    ]);
    let output = run_once_with(
        &root,
        &endpoint.base_url,
        &write_task(&root, "round", "读一下 input.txt 再回答", None),
        4,
    );
    one_shot_ran(&output, "the tool-round run");
    assert_eq!(
        endpoint.request_count(),
        2,
        "one tool round is two requests: the ask and the answer"
    );

    let wire = endpoint.messages();
    let first = &wire[0];
    let second = &wire[1];
    // system + the ask + the per-request environment line (P2-3). The line is the tail of every
    // request and is recomputed for each one, so it is the reason these two counts are one
    // higher than the number of conversation messages: what the round *appended* is still exactly
    // the pair below, which is what `second.len() == first.len() + 2` proves.
    assert_eq!(first.len(), 3, "the first request: {first:#?}");
    assert_eq!(second.len(), 5, "the second request: {second:#?}");

    // The canonical user request: same position, same bytes.
    assert_eq!(first[0]["role"], json!("system"));
    assert_eq!(second[0]["role"], json!("system"));
    assert_eq!(first[0], second[0], "the system prompt did not move");
    assert_eq!(first[1]["role"], json!("user"));
    assert_eq!(second[1]["role"], json!("user"));
    assert_eq!(
        first[1], second[1],
        "the user request is the same message in the same place — it is not moved to the end"
    );

    // What the round appended, in order: the assistant asking for the tool, then the answer.
    assert!(
        second[2]["tool_calls"].is_array(),
        "the appended assistant message carries the call: {second:#?}"
    );
    assert_eq!(second[2]["role"], json!("assistant"));
    assert_eq!(second[3]["role"], json!("tool"));
    // Nothing else between them and the ask: the round appended that pair and nothing more. What
    // follows it is the per-request environment line (P2-3), which is the tail of *every* request
    // and is not a message the round added.
    assert_eq!(second.len(), first.len() + 2);
    assert!(
        second[4]["content"]
            .as_str()
            .is_some_and(|text| text.starts_with("[environment]")),
        "the only message after the pair is the environment line: {second:#?}"
    );

    // And the durable side of the same round: real records, compared, all of the first request's
    // present in the second.
    let store = read_store(&root);
    let projections = projections(&store);
    assert_eq!(projections.len(), 2, "{projections:#?}");
    let assertion = &projections[1]["assertion"];
    assert_eq!(
        assertion["comparison"]["messagePrefix"]["comparedMessages"],
        json!(1),
        "{assertion:#?}"
    );
    assert_eq!(
        assertion["comparison"]["messagePrefix"]["isPrefix"],
        json!(true),
        "the conversation extended: {assertion:#?}"
    );
    let before = projections[0]["projection"]["prefixRecords"]
        .as_array()
        .expect("records")
        .clone();
    let after = projections[1]["projection"]["prefixRecords"]
        .as_array()
        .expect("records")
        .clone();
    assert_eq!(before.len(), 1, "{before:#?}");
    assert_eq!(
        after.len(),
        4,
        "user + assistant + call + result: {after:#?}"
    );
    assert_eq!(before[0], after[0], "the user record is the same record");
    // No per-request block was appended on this turn (it spawned nothing), and the record says so
    // instead of leaving the reader to guess.
    assert!(
        projections[1]["projection"]["injected"].is_null(),
        "{:#?}",
        projections[1]["projection"]
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The same A/B over **two** tool rounds: every legal round appends exactly its own pair, and the
/// canonical user request is still at index 1 in the fourth request.
#[test]
fn two_tool_rounds_only_append_each_round() {
    let root = temp_root("two-rounds");
    std::fs::write(root.join("workspace").join("input.txt"), "the file body").expect("seed");
    let endpoint = Loopback::sequence(vec![
        tool_call_stream("fs_read", json!({"path": "input.txt"})),
        tool_call_stream("fs_read", json!({"path": "input.txt"})),
        text_stream("the answer after two reads"),
    ]);
    let output = run_once_with(
        &root,
        &endpoint.base_url,
        &write_task(&root, "two", "读两次 input.txt 再回答", None),
        5,
    );
    one_shot_ran(&output, "the two-round run");
    assert_eq!(endpoint.request_count(), 3, "two rounds, three requests");

    let wire = endpoint.messages();
    let first = &wire[0];
    // system + the ask + the per-request environment line (P2-3), which every request carries at
    // its tail and rebuilds for itself.
    assert_eq!(first.len(), 3, "{first:#?}");
    for (index, request) in wire.iter().enumerate().skip(1) {
        let previous = &wire[index - 1];
        assert_eq!(
            request.len(),
            previous.len() + 2,
            "request {index} appended exactly its assistant+tool pair: {} vs {}",
            previous.len(),
            request.len()
        );
        assert!(
            request
                .last()
                .and_then(|message| message["content"].as_str())
                .is_some_and(|text| text.starts_with("[environment]")),
            "request {index}: the last message is this request's own environment line: {request:#?}"
        );
        // Every message of the request before it is the same message in the same place, **up to
        // that request's own environment line**: the line is rebuilt per request (the tree may
        // have changed under it), so it is the one message that is not carried forward. It sits
        // last precisely so that everything it is not — the system message, the ask, the tool
        // pairs — keeps its position and its bytes.
        for (position, earlier) in previous[..previous.len() - 1].iter().enumerate() {
            assert_eq!(
                earlier, &request[position],
                "request {index}: message {position} is the same message in the same place"
            );
        }
        assert_eq!(
            request[1]["role"],
            json!("user"),
            "request {index}: the canonical ask is still at index 1"
        );
        assert_eq!(
            request[1]["content"], first[1]["content"],
            "request {index}: and it is the same text, not a re-rendered copy"
        );
    }

    // The durable side: three records lists, each extending the one before.
    let store = read_store(&root);
    let projections = projections(&store);
    assert_eq!(projections.len(), 3, "{projections:#?}");
    for index in 1..projections.len() {
        let assertion = &projections[index]["assertion"];
        assert_eq!(assertion["verdict"], json!("ok"), "{assertion:#?}");
        let before = projections[index - 1]["projection"]["prefixRecords"]
            .as_array()
            .expect("records");
        let after = projections[index]["projection"]["prefixRecords"]
            .as_array()
            .expect("records");
        assert_eq!(
            assertion["comparison"]["messagePrefix"]["comparedMessages"],
            json!(before.len()),
            "request {index} compared every record of the request before it: {assertion:#?}"
        );
        for (position, earlier) in before.iter().enumerate() {
            assert_eq!(
                earlier, &after[position],
                "request {index}: record {position} is unchanged"
            );
        }
        assert_eq!(
            after.len(),
            before.len() + 3,
            "each round adds the assistant message, the call inside it and the answer"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
