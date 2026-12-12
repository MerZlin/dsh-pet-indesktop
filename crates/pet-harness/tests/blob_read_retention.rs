//! `blob.read` over the real IPC surface, against a real retention pass.
//!
//! The store proves the ordering (`crates/pet-store/tests/blob_read_race.rs`); this
//! test proves the *client's* path reaches it. A client asks for content that a
//! record three positions back is the only reference to, exactly while a retention
//! pass is deleting that record and collecting its bytes. The three possible
//! answers are:
//!
//! 1. the content — the read won its window and the collection waited for it;
//! 2. `-32602` `blob_not_referenced` — the collection won and the reference is
//!    gone, which is an honest refusal;
//! 3. `-32603` `storageCode: "blob_missing"` — **never**, because that code means
//!    a surviving record lost its bytes, which is corruption, not retention.
//!
//! The window is held open with the store's seam rather than by luck, so the answer
//! is "the content" here and the assertion is about which half of the race the code
//! resolved, not about timing.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{failpoint, NewEvent, Store};

const SESSION: &str = "session:race";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-blob-race-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:race",
        "instance:race",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

fn plain_event(identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
        json!({
            "submissionId": "submission:s1",
            "acceptanceReceiptRef": "receipt:r1",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

/// Two settled turns, in the shape retention can act on: the first turn's records
/// are the overflow of a one-record window and the only reference to `doomed`.
fn seed(store: &Store) -> (pet_kernel::BlobRef, pet_kernel::BlobRef) {
    let doomed = store
        .put_blob(b"content a pruned record was the only reference to")
        .expect("put doomed");
    let kept = store
        .put_blob(b"content the newest turn keeps")
        .expect("put kept");

    let first = identity("turn:t1");
    store
        .record_turn_start(&first, "turn:t1", Some("submission:s1"))
        .expect("turn start");
    let mut with_doomed = plain_event(&first, "with-doomed");
    with_doomed.payload["outputRef"] = serde_json::to_value(&doomed).expect("ref");
    store
        .append_events(vec![with_doomed, plain_event(&first, "plain")])
        .expect("append first");
    store
        .publish_through(SESSION, BRANCH, 2)
        .expect("publish first");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle first");

    let second = identity("turn:t2");
    store
        .record_turn_start(&second, "turn:t2", Some("submission:s2"))
        .expect("turn start");
    let mut with_kept = plain_event(&second, "with-kept");
    with_kept.payload["outputRef"] = serde_json::to_value(&kept).expect("ref");
    store.append_events(vec![with_kept]).expect("append second");
    store
        .publish_through(SESSION, BRANCH, 3)
        .expect("publish second");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal2")
        .expect("settle second");
    (doomed, kept)
}

fn harness_with(root: &Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:race".to_string();
    config.instance_id = "instance:race".to_string();
    config.instance_epoch = 1;
    config.limits.retention_events = 1;
    config.limits.retention_seconds = 604_800;
    Arc::new(Harness::open(config).expect("the harness opens"))
}

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
}

impl Client {
    fn new(stream: tokio::io::DuplexStream) -> Client {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        let frame = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                let value: Value = serde_json::from_str(&text).expect("frame json");
                if value.get("id").and_then(Value::as_u64) == Some(id) {
                    return value;
                }
                continue;
            }
            let mut chunk = [0u8; 8192];
            let read = tokio::time::timeout(Duration::from_secs(30), self.stream.read(&mut chunk))
                .await
                .expect("no timeout waiting for a frame")
                .expect("read a frame");
            assert!(read > 0, "the server closed before answering {method}");
            self.buffer.extend_from_slice(&chunk[..read]);
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_client_read_during_a_pass_gets_content_or_a_refusal_never_a_fault() {
    let root = temp_root("ipc");
    let harness = harness_with(&root);
    let store = harness.store().clone();
    let (doomed, kept) = seed(&store);

    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    let hello = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "in-process-duplex",
            }),
        )
        .await;
    let profile = hello["result"]["profileId"]
        .as_str()
        .expect("hello names the profile")
        .to_string();

    let seam = Arc::new(failpoint::arm(failpoint::BLOB_READ_AFTER_REFERENCE_CHECK));
    let digest = doomed.digest.clone();
    let read = tokio::spawn(async move {
        let response = client
            .call(
                "blob.read",
                json!({"scope": {"profileId": profile}, "digest": digest}),
            )
            .await;
        (client, response)
    });
    let waiter = Arc::clone(&seam);
    tokio::task::spawn_blocking(move || waiter.wait_hit(Duration::from_secs(30)))
        .await
        .expect("the waiter runs")
        .then_some(())
        .expect("the client's read reached the store's window");

    // A real pass, the same call the harness makes after a turn settles. A plain
    // thread, because `prune` is the blocking API the harness calls through
    // `spawn_blocking`.
    let (pass_tx, pass_rx) = std::sync::mpsc::channel();
    let pruning = store.clone();
    std::thread::spawn(move || {
        let _ = pass_tx.send(pruning.prune());
    });
    let early = pass_rx.recv_timeout(Duration::from_secs(2)).ok();
    let early_note = early.as_ref().map(|result| format!("{result:?}"));
    let bytes_still_there = store.blobs().exists(&doomed.digest);

    seam.release();
    let (mut client, response) = read.await.expect("the read task finishes");
    let outcome = match early {
        Some(outcome) => outcome,
        None => pass_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the pass finishes once the read is released"),
    }
    .expect("the pass succeeds");

    assert!(
        early_note.is_none(),
        "the collection waited for the read that was inside its window; the pass \
         finished first with {early_note:?}"
    );
    assert!(
        bytes_still_there,
        "the bytes are on disk while the read is inside its window"
    );
    assert_eq!(
        response["result"]["kind"], "blob",
        "the client gets its content, not a fault: {response}"
    );
    assert_eq!(
        response["result"]["text"], "content a pruned record was the only reference to",
        "{response}"
    );
    assert!(
        response.get("error").is_none(),
        "a client that won its window never sees -32603: {response}"
    );
    assert_eq!(
        outcome.pruned_blobs, 1,
        "the deferred collection still ran: {outcome:?}"
    );
    assert!(
        !store.blobs().exists(&doomed.digest),
        "the bytes are collected after the read, not instead of it"
    );
    assert!(
        store.blobs().exists(&kept.digest),
        "the surviving turn's content is untouched"
    );

    let _ = client.call("server.shutdown", json!({"owner": true})).await;
}
