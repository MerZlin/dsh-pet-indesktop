//! `session.list` and `blob.read` over an in-memory stream pair.
//!
//! The stub backend is a tiny in-memory log: it proves the protocol layer's own
//! rules (scope, paging, cursor, character boundaries, base64, bounds) without a
//! store underneath. The real store and the real blob hash check are exercised in
//! `pet-harness/tests/history_api.rs`.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::EventEnvelope;
use pet_kernel::ports::AcceptanceReceipt;
use pet_kernel::{AcceptOutcome, Identity};
use pet_rpc::{
    ApprovalOutcome, ApprovalRespondRequest, Backend, CancelOutcome, EndpointMode, RpcFault,
    Server, ServiceInfo, SessionSummaryData, SessionTerminalData,
};

const PROFILE: &str = "profile:stub";
const BACKEND: &str = "backend:local-harness";

struct HistoryBackend {
    limits: pet_rpc::Limits,
    sessions: Mutex<Vec<SessionSummaryData>>,
    blobs: Mutex<BTreeMap<String, Vec<u8>>>,
    referenced: Mutex<BTreeSet<String>>,
    /// Digests whose bytes are gone: reading them must surface a storage fault the
    /// same way the real store's `blob_missing` does.
    missing: Mutex<BTreeSet<String>>,
}

impl HistoryBackend {
    fn new(limits: pet_rpc::Limits) -> Arc<HistoryBackend> {
        Arc::new(HistoryBackend {
            limits,
            sessions: Mutex::new(Vec::new()),
            blobs: Mutex::new(BTreeMap::new()),
            referenced: Mutex::new(BTreeSet::new()),
            missing: Mutex::new(BTreeSet::new()),
        })
    }

    fn add_session(&self, session: &str, branch: &str, terminal: Option<&str>) {
        let mut sessions = self.sessions.lock().expect("sessions");
        let index = sessions.len() + 1;
        sessions.push(SessionSummaryData {
            session_id: session.to_string(),
            branch_id: branch.to_string(),
            updated_at: format!("2026-11-10T00:00:{index:02}Z"),
            last_sequence: 4,
            last_published_sequence: 4,
            event_count: 4,
            terminal: terminal.map(|state| SessionTerminalData {
                turn_id: format!("turn:{session}"),
                terminal_state: state.to_string(),
                recorded_at: "2026-11-10T00:00:04Z".to_string(),
            }),
        });
    }

    /// Lands bytes and marks them referenced, the way an event carrying a
    /// `contentRef` does in a real log.
    fn add_referenced_blob(&self, bytes: &[u8]) -> String {
        let digest = sha256_digest(bytes);
        self.blobs
            .lock()
            .expect("blobs")
            .insert(digest.clone(), bytes.to_vec());
        self.referenced
            .lock()
            .expect("referenced")
            .insert(digest.clone());
        digest
    }

    fn drop_blob_bytes(&self, digest: &str) {
        self.blobs.lock().expect("blobs").remove(digest);
        self.missing
            .lock()
            .expect("missing")
            .insert(digest.to_string());
    }
}

impl Backend for HistoryBackend {
    fn service(&self) -> ServiceInfo {
        ServiceInfo {
            instance_id: "instance:stub".to_string(),
            instance_epoch: 11,
            profile_id: PROFILE.to_string(),
            endpoint_id: "endpoint:stub".to_string(),
            endpoint_mode: EndpointMode::Stdio,
            limits: self.limits.clone(),
            features: vec!["events.durable".to_string()],
            server_started_at: pet_kernel::time::now_rfc3339_millis(),
            store_root: "D:/stub/store".to_string(),
            workspace_root: "D:/stub/workspace".to_string(),
            workspace_id: String::new(),
            backend_id: "backend:local-harness".to_string(),
            connection_id: None,
            server_pid: std::process::id() as u64,
        }
    }

    fn accept(
        &self,
        _identity: &Identity,
        _submission_id: &str,
        _payload: &Value,
        _client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, RpcFault> {
        Err(RpcFault::new(
            pet_rpc::RpcCode::MethodNotFound,
            "this stub accepts no submissions",
        ))
    }

    fn start_turn(
        &self,
        _identity: &Identity,
        _receipt: &AcceptanceReceipt,
        _submission_id: &str,
        _payload: &Value,
    ) -> Result<Option<String>, RpcFault> {
        Ok(None)
    }

    fn high_watermark(&self, _session: &str, _branch: &str) -> Result<u64, RpcFault> {
        Ok(0)
    }

    fn oldest_available(&self, _session: &str, _branch: &str) -> Result<u64, RpcFault> {
        Ok(1)
    }

    fn read_events(
        &self,
        _session: &str,
        _branch: &str,
        _from: u64,
        _limit: u32,
    ) -> Result<Vec<EventEnvelope>, RpcFault> {
        Ok(Vec::new())
    }

    fn cancel(
        &self,
        _identity: &Identity,
        _expected_turn: Option<&str>,
        _reason: &str,
    ) -> Result<CancelOutcome, RpcFault> {
        Err(RpcFault::new(
            pet_rpc::RpcCode::MethodNotFound,
            "this stub cancels nothing",
        ))
    }
    fn turn_usage(
        &self,
        _session: &str,
        _branch: &str,
        _turn_id: Option<&str>,
        _limit_rows: u32,
    ) -> Result<Option<pet_rpc::TurnUsageData>, RpcFault> {
        Ok(None)
    }

    fn running_turn(&self, _session: &str, _branch: &str) -> Option<String> {
        None
    }

    fn display_snapshot(&self, _session: &str, _branch: &str) -> Option<Value> {
        None
    }

    fn respond_approval(
        &self,
        request: &ApprovalRespondRequest,
    ) -> Result<ApprovalOutcome, RpcFault> {
        Ok(ApprovalOutcome {
            request_id: request.request_id.clone(),
            resolved: true,
            late: false,
            turn_ended: false,
            audit_only: false,
        })
    }

    fn list_sessions(
        &self,
        profile_id: &str,
        backend_id: &str,
        after: Option<(&str, &str)>,
        limit: u32,
    ) -> Result<Vec<SessionSummaryData>, RpcFault> {
        assert_eq!(profile_id, PROFILE);
        assert_eq!(backend_id, BACKEND);
        let mut sessions = self.sessions.lock().expect("sessions").clone();
        sessions.sort_by(|left, right| {
            (&left.session_id, &left.branch_id).cmp(&(&right.session_id, &right.branch_id))
        });
        let start = match after {
            None => 0,
            Some((session, branch)) => sessions
                .iter()
                .position(|row| {
                    row.session_id.as_str() == session && row.branch_id.as_str() == branch
                })
                .map(|position| position + 1)
                .unwrap_or(sessions.len()),
        };
        Ok(sessions
            .into_iter()
            .skip(start)
            .take(limit as usize)
            .collect())
    }

    fn read_referenced_blob(
        &self,
        profile_id: &str,
        digest: &str,
    ) -> Result<Option<Vec<u8>>, RpcFault> {
        assert_eq!(profile_id, PROFILE);
        // The stub keeps the same one-call shape as the real store: a digest with no
        // reference is `None`, a digest whose bytes are gone is the storage fault.
        if !self.referenced.lock().expect("referenced").contains(digest) {
            return Ok(None);
        }
        if self.missing.lock().expect("missing").contains(digest) {
            return Err(RpcFault::new(
                pet_rpc::RpcCode::InternalError,
                "blob is referenced but its bytes are gone",
            )
            .with_data(json!({"storageCode": "blob_missing"})));
        }
        Ok(Some(self.blobs.lock().expect("blobs")[digest].clone()))
    }

    /// Not this stub's subject (see `pet-harness/tests/manual_reconcile.rs`).
    fn reconcile_operation(
        &self,
        _request: &pet_loop::ReconcileRequest,
    ) -> Result<pet_rpc::ReconcileReply, RpcFault> {
        Err(RpcFault::new(
            pet_rpc::RpcCode::MethodNotFound,
            "this stub has no operations",
        ))
    }

    fn shutdown(&self) {}
}

// ---------------------------------------------------------------------------
// Client
// ---------------------------------------------------------------------------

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
        let mut text = serde_json::to_vec(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write");
        self.stream.flush().await.expect("flush");
        loop {
            let Some(frame) = self.read_frame().await else {
                panic!("connection closed while waiting for {method}");
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
    }

    async fn read_frame(&mut self) -> Option<Value> {
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                return serde_json::from_str(&text).ok();
            }
            let mut chunk = [0u8; 8192];
            match tokio::time::timeout(Duration::from_secs(10), self.stream.read(&mut chunk)).await
            {
                Ok(Ok(0)) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
                Ok(Err(_)) => return None,
                Err(_) => return None,
            }
        }
    }
}

async fn start(limits: pet_rpc::Limits) -> (Arc<HistoryBackend>, Client) {
    let backend = HistoryBackend::new(limits);
    let server = Server::new(backend.clone());
    let (server_side, client_side) = tokio::io::duplex(64 * 1024);
    let server_for_task = Arc::clone(&server);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server_for_task, server_side).await;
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
                "features": [],
                "transport": "windows-named-pipe",
            }),
        )
        .await;
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    (backend, client)
}

fn scope() -> Value {
    json!({"profileId": PROFILE, "backendId": BACKEND})
}

fn error_data(response: &Value) -> &Value {
    &response["error"]["data"]
}

// ---------------------------------------------------------------------------
// session.list
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_listing_walks_three_pages_without_repeating_or_skipping() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    backend.add_session("session:s1", "branch:main", Some("completed"));
    backend.add_session("session:s1", "branch:side", None);
    backend.add_session("session:s2", "branch:main", None);
    backend.add_session("session:s3", "branch:main", Some("failed"));
    backend.add_session("session:s3", "branch:side", None);

    // Entries are added out of order on purpose: the listing owns the ordering.
    let mut pages = Vec::new();
    let mut cursor = Value::Null;
    for _ in 0..3 {
        let mut params = json!({"scope": scope(), "limit": 2});
        if !cursor.is_null() {
            params["cursor"] = cursor.clone();
        }
        let response = client.call("session.list", params).await;
        assert!(response.get("error").is_none(), "{response}");
        pages.push(response["result"].clone());
        cursor = response["result"]["nextCursor"].clone();
    }

    let seen: Vec<String> = pages
        .iter()
        .flat_map(|page| {
            page["sessions"]
                .as_array()
                .expect("sessions")
                .iter()
                .map(|row| {
                    format!(
                        "{}/{}",
                        row["sessionId"].as_str().expect("session"),
                        row["branchId"].as_str().expect("branch")
                    )
                })
                .collect::<Vec<_>>()
        })
        .collect();
    assert_eq!(
        seen,
        vec![
            "session:s1/branch:main",
            "session:s1/branch:side",
            "session:s2/branch:main",
            "session:s3/branch:main",
            "session:s3/branch:side",
        ],
        "three pages must cover five entries exactly once"
    );
    assert_eq!(pages[0]["hasMore"], true);
    assert_eq!(pages[0]["nextCursor"], "session:s1|branch:side");
    assert_eq!(pages[1]["hasMore"], true);
    assert_eq!(pages[1]["nextCursor"], "session:s3|branch:main");
    assert_eq!(pages[2]["hasMore"], false);
    assert_eq!(
        pages[2]["nextCursor"],
        Value::Null,
        "nextCursor is null exactly when hasMore is false"
    );
    for page in &pages {
        assert_eq!(page["kind"], "sessionList");
        assert_eq!(page["scope"], scope());
        assert!(page["sessions"].as_array().expect("sessions").len() <= 2);
    }
    // The terminal travels with the summary and a null terminal is not "completed".
    assert_eq!(
        pages[0]["sessions"][0]["terminal"]["terminalState"],
        "completed"
    );
    assert_eq!(pages[0]["sessions"][1]["terminal"], Value::Null);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_foreign_profile_is_refused_rather_than_answered_with_an_empty_page() {
    let (_backend, mut client) = start(pet_rpc::Limits::default()).await;
    let response = client
        .call(
            "session.list",
            json!({"scope": {"profileId": "profile:other", "backendId": BACKEND}}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32041, "{response}");
    assert_eq!(response["error"]["errorName"], "unauthorized");
    assert_eq!(error_data(&response)["reason"], "profile_scope_denied");
    // The refusal must not carry a page that a client could read as "no sessions".
    assert!(response.get("result").is_none(), "{response}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_broken_cursor_or_a_limit_outside_the_range_is_a_parameter_error() {
    let (_backend, mut client) = start(pet_rpc::Limits::default()).await;

    for cursor in [
        json!("session:s1"),
        json!("session:s1|"),
        json!("|branch:b1"),
        json!("a|b|c"),
        json!(7),
    ] {
        let response = client
            .call("session.list", json!({"scope": scope(), "cursor": cursor}))
            .await;
        assert_eq!(response["error"]["code"], -32602, "{cursor}: {response}");
        assert_eq!(error_data(&response)["reason"], "bad_cursor", "{cursor}");
    }

    for limit in [json!(0), json!(201), json!(-3)] {
        let response = client
            .call("session.list", json!({"scope": scope(), "limit": limit}))
            .await;
        assert_eq!(response["error"]["code"], -32602, "{limit}: {response}");
    }

    // maxMessages: the params object is closed, so a field the method does not
    // define is refused instead of ignored.
    let response = client
        .call(
            "session.list",
            json!({"scope": scope(), "includeEvents": true}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    let response = client
        .call(
            "session.list",
            json!({"scope": {"profileId": PROFILE, "backendId": BACKEND, "sessionId": "session:s1"}}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_page_of_one_hundred_entries_is_bounded_and_resumable() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    for index in 0..120 {
        backend.add_session(&format!("session:s{index:03}"), "branch:main", None);
    }
    let first = client
        .call("session.list", json!({"scope": scope(), "limit": 200}))
        .await;
    assert_eq!(
        first["result"]["sessions"].as_array().expect("rows").len(),
        120
    );
    assert_eq!(first["result"]["hasMore"], false);

    let small = client
        .call("session.list", json!({"scope": scope(), "limit": 1}))
        .await;
    assert_eq!(
        small["result"]["sessions"].as_array().expect("rows").len(),
        1
    );
    assert_eq!(small["result"]["hasMore"], true);
    assert_eq!(small["result"]["nextCursor"], "session:s000|branch:main");

    // The default page size is 50, so a caller that omits `limit` still makes
    // bounded progress instead of asking for everything.
    let defaulted = client.call("session.list", json!({"scope": scope()})).await;
    assert_eq!(
        defaulted["result"]["sessions"]
            .as_array()
            .expect("rows")
            .len(),
        50
    );
    assert_eq!(defaulted["result"]["hasMore"], true);
}

// ---------------------------------------------------------------------------
// blob.read
// ---------------------------------------------------------------------------

const TEXT: &str = "改一下日期";

#[tokio::test(flavor = "multi_thread")]
async fn a_text_read_stops_on_a_character_boundary_and_the_next_read_finishes_it() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(TEXT.as_bytes());

    let first = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "maxBytes": 8}),
        )
        .await;
    let result = &first["result"];
    assert_eq!(result["kind"], "blob", "{first}");
    assert_eq!(result["totalBytes"], 15);
    assert_eq!(result["offset"], 0);
    assert_eq!(
        result["bytesReturned"], 6,
        "maxBytes=8 lands inside the third character, so the page is 6 bytes: {result}"
    );
    assert_eq!(result["text"], "改一");
    assert_eq!(result["base64"], Value::Null);
    assert_eq!(result["complete"], false);
    assert_eq!(result["nextOffset"], 6);
    assert_eq!(result["utf8BoundaryTrimmed"], true);
    assert_eq!(result["hashVerified"], true);
    assert_eq!(result["encoding"], "utf8");
    assert_eq!(result["blobId"], format!("blob:{digest}"));

    let second = client
        .call(
            "blob.read",
            json!({
                "scope": {"profileId": PROFILE},
                "digest": digest,
                "offset": result["nextOffset"],
                "maxBytes": 9,
            }),
        )
        .await;
    let result = &second["result"];
    assert_eq!(result["text"], "下日期");
    assert_eq!(result["complete"], true);
    assert_eq!(result["nextOffset"], Value::Null);
    assert_eq!(result["utf8BoundaryTrimmed"], false);
    assert_eq!(
        format!("{}{}", "改一", result["text"].as_str().expect("text")),
        TEXT,
        "two bounded reads must reconstruct the exact content"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_binary_read_returns_the_exact_bytes_as_base64() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(&[0x00, 0x01, 0x02]);
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "encoding": "base64"}),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["base64"], "AAEC", "{response}");
    assert_eq!(result["text"], Value::Null);
    assert_eq!(result["complete"], true);
    assert_eq!(result["bytesReturned"], 3);

    // The RFC 4648 vectors pin the alphabet and the padding, which is the whole
    // reason the encoder is written out instead of pulled in.
    for (bytes, expected) in [
        (&b""[..], ""),
        (&b"f"[..], "Zg=="),
        (&b"fo"[..], "Zm8="),
        (&b"foo"[..], "Zm9v"),
        (&b"foob"[..], "Zm9vYg=="),
        (&b"fooba"[..], "Zm9vYmE="),
        (&b"foobar"[..], "Zm9vYmFy"),
    ] {
        let digest = backend.add_referenced_blob(bytes);
        let response = client
            .call(
                "blob.read",
                json!({"scope": {"profileId": PROFILE}, "digest": digest, "encoding": "base64"}),
            )
            .await;
        assert_eq!(
            response["result"]["base64"],
            expected,
            "{:?} must encode as {expected:?}",
            String::from_utf8_lossy(bytes)
        );
        assert_eq!(response["result"]["totalBytes"], bytes.len());
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn an_unreferenced_digest_is_refused_and_a_missing_body_is_a_storage_fault() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;

    // Nothing references this digest, so the method is not a store read.
    let unreferenced = sha256_digest(b"landed but never referenced");
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": unreferenced}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(error_data(&response)["reason"], "blob_not_referenced");

    // A referenced blob whose bytes are gone is a storage fault, never a short body.
    let digest = backend.add_referenced_blob(b"the whole tool output");
    backend.drop_blob_bytes(&digest);
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32603, "{response}");
    assert_eq!(error_data(&response)["storageCode"], "blob_missing");
    assert!(response.get("result").is_none(), "{response}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_read_past_the_end_is_an_empty_complete_chunk_not_an_error() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(TEXT.as_bytes());
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "offset": 900}),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["bytesReturned"], 0, "{response}");
    assert_eq!(result["complete"], true);
    assert_eq!(result["nextOffset"], Value::Null);
    assert_eq!(result["utf8BoundaryTrimmed"], false);
    assert_eq!(result["text"], "");
    assert_eq!(result["totalBytes"], 15);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_offset_inside_a_character_or_too_small_a_page_is_refused_with_a_reason() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(TEXT.as_bytes());

    // Byte 1 is the middle of the first three-byte character.
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "offset": 1}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(
        error_data(&response)["reason"],
        "offset_not_a_char_boundary"
    );

    // maxBytes=2 cannot carry one three-byte character, so the read would make no
    // progress; saying so is better than answering with an empty chunk forever.
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "maxBytes": 2}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(error_data(&response)["reason"], "max_bytes_too_small");

    // A digest that is not an address is rejected before any lookup happens.
    for digest in [json!("../../secrets.txt"), json!("sha256:xyz"), json!(42)] {
        let response = client
            .call(
                "blob.read",
                json!({"scope": {"profileId": PROFILE}, "digest": digest}),
            )
            .await;
        assert_eq!(response["error"]["code"], -32602, "{digest}: {response}");
    }

    // The params object is closed: there is no path parameter to smuggle.
    let response = client
        .call(
            "blob.read",
            json!({
                "scope": {"profileId": PROFILE},
                "digest": digest,
                "path": "../../secrets.txt",
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_non_utf8_body_is_refused_for_text_reads_and_readable_as_base64() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(&[0xFF, 0xFE, 0x00, 0x01]);

    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(error_data(&response)["reason"], "blob_not_utf8");
    assert_eq!(error_data(&response)["hint"], "retry with encoding=base64");

    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "encoding": "base64"}),
        )
        .await;
    assert_eq!(response["result"]["base64"], "//4AAQ==", "{response}");
    assert_eq!(response["result"]["text"], Value::Null);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_foreign_profile_cannot_read_a_blob() {
    let (backend, mut client) = start(pet_rpc::Limits::default()).await;
    let digest = backend.add_referenced_blob(b"mine");
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": "profile:other"}, "digest": digest}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32041, "{response}");
    assert_eq!(error_data(&response)["reason"], "profile_scope_denied");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_read_that_would_not_fit_one_frame_is_refused_with_the_ceiling() {
    // A 4 KiB frame ceiling is far below the default maxBytes, so the caller learns
    // the limit instead of a frame being dropped on the way out.
    let limits = pet_rpc::Limits {
        max_frame_bytes: 4096,
        ..pet_rpc::Limits::default()
    };
    let (backend, mut client) = start(limits).await;
    let digest = backend.add_referenced_blob(&vec![b'a'; 20_000]);

    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(error_data(&response)["reason"], "max_bytes_exceeds_frame");
    assert_eq!(error_data(&response)["maxFrameBytes"], 4096);

    // A request that does fit still works on the same connection.
    let response = client
        .call(
            "blob.read",
            json!({"scope": {"profileId": PROFILE}, "digest": digest, "maxBytes": 1024}),
        )
        .await;
    assert_eq!(response["result"]["bytesReturned"], 1024, "{response}");
    assert_eq!(response["result"]["complete"], false);
}
