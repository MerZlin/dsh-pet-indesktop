//! Protocol tests over an in-memory stream pair: handshake, submit, attach (with
//! the atomic handover), cancel, backpressure and display supersede.
//!
//! The transport is `tokio::io::duplex`, which exercises the same framing and
//! lane code the named pipe uses; the pipe itself is covered by the harness
//! end-to-end test.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::Notify;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Stage, Watermark};
use pet_kernel::ports::AcceptanceReceipt;
use pet_kernel::{AcceptanceReceipt as Receipt, Identity};
use pet_rpc::server::SideQuestionStart;
use pet_rpc::{
    ApprovalFanoutDecision, ApprovalFanoutRequest, ApprovalOutcome, ApprovalRespondRequest,
    Backend, CancelOutcome, EndpointMode, RpcCode, RpcFault, Server, ServiceInfo,
};

// ---------------------------------------------------------------------------
// Stub backend
// ---------------------------------------------------------------------------

struct StubBackend {
    instance_id: String,
    epoch: u64,
    limits: pet_rpc::Limits,
    acceptances: Mutex<BTreeMap<String, (String, Receipt)>>,
    events: Mutex<Vec<EventEnvelope>>,
    started_turns: AtomicU64,
    cancels: AtomicU64,
    /// The turn this "branch" is running, if any. A set value makes `start_turn`
    /// refuse the way the harness does ("one turn per session/branch") and is what
    /// `running_turn` reports.
    running: Mutex<Option<String>>,
    /// When set, `high_watermark` publishes one event from another thread first:
    /// exactly the interleaving a naive "read history then subscribe" gets wrong.
    publish_on_high_watermark: Mutex<Option<(Arc<Server>, EventEnvelope)>>,
    /// The oldest sequence the "store" still holds. `1` — nothing pruned — unless a
    /// test prunes, which is how a cursor below the retention floor is reached without
    /// a real pruner.
    retention_floor: AtomicU64,
    /// Canned per-turn ledgers, keyed by the turn id the terminal names. A turn that is
    /// absent has no ledger (still running, or its record was pruned) — the two cases
    /// `usage.query` must refuse rather than answer with an empty list.
    usage_ledgers: Mutex<BTreeMap<String, pet_rpc::TurnUsageData>>,
    /// The turn the *backend* sees running when `cancel` takes its own lock.
    ///
    /// Set independently of `running` on purpose: it models the interleaving the A2
    /// defect lives in — the RPC layer looked at `running_turn` and saw nothing (or an
    /// older turn), and by the time the backend takes its lock a newer turn is there.
    cancel_sees_running: Mutex<Option<String>>,
    /// Every `expectedTurnId` the RPC layer handed to the backend.
    cancel_expectations: Mutex<Vec<Option<String>>>,
    /// The configuration surface, when this stub is standing in for a harness. Left
    /// `None` by every other test on purpose: a backend that does not own configuration
    /// is the case that must answer `-32601` instead of fabricating a document.
    config: Mutex<Option<Arc<dyn pet_rpc::ConfigPort>>>,
    /// The child-task surface, likewise `None` unless a test is about it.
    tasks: Mutex<Option<Arc<dyn pet_rpc::TaskPort>>>,
    /// The background-service surface, likewise `None` unless a test is about it.
    background: Mutex<Option<Arc<dyn pet_rpc::BackgroundPort>>>,
    /// The compaction a test armed, taken by the next `compact_session` call.
    compact: Mutex<Option<StubCompact>>,
    /// How many armed compaction runs are currently in flight; a second request while
    /// one runs reports the contract's structured `alreadyRunning`.
    compact_active: AtomicU64,
    /// Every `session.sideQuestionCancel` the RPC layer delivered to the backend.
    side_question_cancels: AtomicU64,
    /// The answer the next `/btw` run returns, when a test armed one.
    side_question_answer: Mutex<Option<String>>,
}

/// One armed compaction. `started` fires when the backend run begins, `release`
/// lets it answer, and `dropped` fires when the run's future is dropped — which is
/// the only cancellation a disconnect has, and exactly what must happen on EOF.
struct StubCompact {
    started: Arc<Notify>,
    release: Arc<Notify>,
    dropped: Arc<Notify>,
    result: Value,
}

/// The test's half of a [`StubCompact`]: the clock a test waits on, so nothing
/// ever sleeps to guess where the run is.
struct CompactHandle {
    started: Arc<Notify>,
    release: Arc<Notify>,
    dropped: Arc<Notify>,
}

impl StubBackend {
    fn new(limits: pet_rpc::Limits) -> Arc<StubBackend> {
        Arc::new(StubBackend {
            instance_id: "instance:stub".to_string(),
            epoch: 7,
            limits,
            acceptances: Mutex::new(BTreeMap::new()),
            events: Mutex::new(Vec::new()),
            started_turns: AtomicU64::new(0),
            cancels: AtomicU64::new(0),
            running: Mutex::new(None),
            publish_on_high_watermark: Mutex::new(None),
            retention_floor: AtomicU64::new(1),
            usage_ledgers: Mutex::new(BTreeMap::new()),
            cancel_sees_running: Mutex::new(None),
            cancel_expectations: Mutex::new(Vec::new()),
            config: Mutex::new(None),
            tasks: Mutex::new(None),
            background: Mutex::new(None),
            compact: Mutex::new(None),
            compact_active: AtomicU64::new(0),
            side_question_cancels: AtomicU64::new(0),
            side_question_answer: Mutex::new(None),
        })
    }

    /// Hands this stub the configuration surface, the way `pet-harness`'s own backend
    /// does.
    fn serve_config(&self, port: Arc<dyn pet_rpc::ConfigPort>) {
        *self.config.lock().expect("config") = Some(port);
    }

    /// Hands this stub the child-task surface, likewise.
    fn serve_tasks(&self, port: Arc<dyn pet_rpc::TaskPort>) {
        *self.tasks.lock().expect("tasks") = Some(port);
    }

    fn serve_background(&self, port: Arc<dyn pet_rpc::BackgroundPort>) {
        *self.background.lock().expect("background") = Some(port);
    }

    /// Makes the branch busy with `turn_id`, or idle again.
    fn set_running(&self, turn_id: Option<&str>) {
        *self.running.lock().expect("running") = turn_id.map(str::to_string);
    }

    /// The receipt a submission was actually accepted with, as the store holds it.
    fn receipt_of(&self, session: &str, branch: &str, submission_id: &str) -> Option<Receipt> {
        self.acceptances
            .lock()
            .expect("acceptances")
            .get(&format!("{session}:{branch}:{submission_id}"))
            .map(|(_, receipt)| receipt.clone())
    }

    fn push_event(&self, event: EventEnvelope) {
        self.events.lock().expect("events").push(event);
    }

    /// Drops everything below `floor`, as a pruner would.
    fn prune_below(&self, floor: u64) {
        self.retention_floor.store(floor, Ordering::SeqCst);
        self.events
            .lock()
            .expect("events")
            .retain(|event| event.sequence >= floor);
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.events.lock().expect("events").clone()
    }

    /// Publishes a ledger for `turn_id`, as a settled turn would have left behind.
    fn set_usage(&self, turn_id: &str, rows: Vec<Value>, complete: bool, missing: Vec<&str>) {
        self.usage_ledgers.lock().expect("usage").insert(
            turn_id.to_string(),
            pet_rpc::TurnUsageData {
                turn_id: turn_id.to_string(),
                requests: rows,
                usage_complete: complete,
                missing_request_ids: missing.into_iter().map(str::to_string).collect(),
                truncated: false,
            },
        );
    }

    /// Arms the next `session.compact`: the run announces its start, waits for
    /// `release`, then answers with `result`.
    fn arm_compact(&self, result: Value) -> CompactHandle {
        let handle = CompactHandle {
            started: Arc::new(Notify::new()),
            release: Arc::new(Notify::new()),
            dropped: Arc::new(Notify::new()),
        };
        *self.compact.lock().expect("compact") = Some(StubCompact {
            started: Arc::clone(&handle.started),
            release: Arc::clone(&handle.release),
            dropped: Arc::clone(&handle.dropped),
            result,
        });
        handle
    }

    /// Arms the next `session.sideQuestion` to answer with `answer`.
    fn set_side_question_answer(&self, answer: &str) {
        *self.side_question_answer.lock().expect("side question") = Some(answer.to_string());
    }
}

impl Backend for StubBackend {
    fn config_port(&self) -> Option<Arc<dyn pet_rpc::ConfigPort>> {
        self.config.lock().expect("config").clone()
    }

    fn task_port(&self) -> Option<Arc<dyn pet_rpc::TaskPort>> {
        self.tasks.lock().expect("tasks").clone()
    }

    fn background_port(&self) -> Option<Arc<dyn pet_rpc::BackgroundPort>> {
        self.background.lock().expect("background").clone()
    }

    fn service(&self) -> ServiceInfo {
        ServiceInfo {
            instance_id: self.instance_id.clone(),
            instance_epoch: self.epoch,
            profile_id: "profile:stub".to_string(),
            endpoint_id: "endpoint:stub".to_string(),
            endpoint_mode: EndpointMode::WindowsNamedPipe,
            limits: self.limits.clone(),
            features: vec!["events.durable".to_string(), "plan-revision-v1".to_string()],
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
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
        _client_digest: Option<&str>,
    ) -> Result<pet_kernel::AcceptOutcome, RpcFault> {
        let digest = pet_kernel::canonical::payload_digest(payload)
            .map_err(|error| RpcFault::new(pet_rpc::RpcCode::InvalidParams, error.to_string()))?;
        let key = format!(
            "{}:{}:{submission_id}",
            identity.session_id, identity.branch_id
        );
        let mut map = self.acceptances.lock().expect("acceptances");
        if let Some((stored, receipt)) = map.get_mut(&key) {
            if stored == &digest {
                let snapshot = receipt.clone();
                if submission_id == "submission:crossed-terminal" && receipt.result_ref.is_none() {
                    receipt.result_ref = Some("event:already-admitted".into());
                }
                return Ok(pet_kernel::AcceptOutcome::Duplicate(snapshot));
            }
            return Ok(pet_kernel::AcceptOutcome::Conflict {
                dedup_key: pet_kernel::DedupKey::from_identity(identity, submission_id),
                stored_digest: stored.clone(),
                offered_digest: digest,
                receipt: receipt.clone(),
            });
        }
        let receipt = Receipt {
            receipt_id: format!(
                "receipt:{}",
                submission_id
                    .split_once(':')
                    .map(|(_, rest)| rest)
                    .unwrap_or(submission_id)
            ),
            accepted_sequence: map.len() as u64 + 1,
            accepted_at: pet_kernel::time::now_rfc3339_millis(),
            payload_digest: digest.clone(),
            status: "accepted".to_string(),
            result_ref: None,
            turn_id: None,
            delivery_status: None,
            plan_revision: None,
        };
        map.insert(key, (digest, receipt.clone()));
        Ok(pet_kernel::AcceptOutcome::New(receipt))
    }

    fn start_turn(
        &self,
        identity: &Identity,
        receipt: &AcceptanceReceipt,
        submission_id: &str,
        _payload: &Value,
    ) -> Result<Option<String>, RpcFault> {
        if let Some(running) = self.running.lock().expect("running").clone() {
            // The harness refuses a second turn on the same branch; the submission
            // stays accepted-but-unadmitted, exactly as it does against the store.
            return Err(RpcFault::new(
                pet_rpc::RpcCode::ProtocolViolation,
                "a turn is already running for this session/branch",
            )
            .with_data(json!({"runningTurnId": running})));
        }
        if submission_id == "submission:crossed-terminal" {
            return Ok(None);
        }
        self.started_turns.fetch_add(1, Ordering::SeqCst);
        // The loop admits the accepted submission when the turn's first event lands
        // (`Store::admit_submission`), so the stored receipt gains a `resultRef`.
        // That field is what tells a later resend that this one has really run.
        let key = format!(
            "{}:{}:{submission_id}",
            identity.session_id, identity.branch_id
        );
        let mut map = self.acceptances.lock().expect("acceptances");
        if let Some((_, stored)) = map.get_mut(&key) {
            if stored.result_ref.is_none() {
                stored.result_ref = Some(format!("event:{}", receipt.receipt_id));
            }
        }
        // The turn that took this submission — what the receipt reports back. The
        // stub does not mark the branch busy: the harness releases it at the
        // terminal, and the tests that need a busy branch set `running` themselves.
        Ok(Some(format!(
            "turn:stub-{}",
            submission_id.rsplit(':').next().unwrap_or("1")
        )))
    }

    fn history_memory(
        &self,
        identity: &Identity,
        mode: Option<&str>,
        _before: Option<u64>,
        _limit: Option<usize>,
        _event: Option<&str>,
        _candidate: Option<&Value>,
    ) -> Result<Value, RpcFault> {
        assert_eq!(mode, Some("clear"));
        Ok(json!({"kind":"historyInvalidated", "invalidated":true,
            "branchCoordinates":{(identity.branch_id.clone()):{"visibleThroughSequence":0,"historyVersion":1}}}))
    }

    fn high_watermark(&self, session: &str, branch: &str) -> Result<u64, RpcFault> {
        if let Some((server, event)) = self
            .publish_on_high_watermark
            .lock()
            .expect("publish hook")
            .take()
        {
            // Another thread takes the publish gate while attach is inside its
            // critical section: with the gate in place this blocks until the
            // subscription exists, so the client cannot miss the event.
            let event_for_thread = event.clone();
            self.push_event(event);
            std::thread::spawn(move || {
                server.fanout().durable(&event_for_thread);
            });
        }
        Ok(self
            .events()
            .iter()
            .filter(|event| {
                event.identity.session_id == session
                    && event.identity.branch_id == branch
                    && event.watermark.stage == Stage::Published
            })
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0))
    }

    fn oldest_available(&self, _session: &str, _branch: &str) -> Result<u64, RpcFault> {
        Ok(self.retention_floor.load(Ordering::SeqCst))
    }

    fn read_events(
        &self,
        session: &str,
        branch: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, RpcFault> {
        Ok(self
            .events()
            .into_iter()
            .filter(|event| {
                event.identity.session_id == session
                    && event.identity.branch_id == branch
                    && event.sequence >= from
                    && event.watermark.stage == Stage::Published
            })
            .take(limit as usize)
            .collect())
    }

    fn turn_usage(
        &self,
        _session: &str,
        _branch: &str,
        turn_id: Option<&str>,
        limit_rows: u32,
    ) -> Result<Option<pet_rpc::TurnUsageData>, RpcFault> {
        let ledgers = self.usage_ledgers.lock().expect("usage");
        let mut ledger = match turn_id {
            Some(id) => ledgers.get(id).cloned(),
            // "Newest terminal" in this stub is the last ledger inserted.
            None => ledgers.values().next_back().cloned(),
        };
        if let Some(ledger) = ledger.as_mut() {
            let truncated = ledger.requests.len() > limit_rows as usize;
            ledger.requests.truncate(limit_rows as usize);
            ledger.truncated = truncated;
        }
        Ok(ledger)
    }

    fn cancel(
        &self,
        identity: &Identity,
        expected_turn: Option<&str>,
        _reason: &str,
    ) -> Result<CancelOutcome, RpcFault> {
        // The stub mirrors the backend contract: the named turn is validated where the
        // running turn is taken, so the interleaving the RPC layer cannot see is
        // refused here.
        self.cancel_expectations
            .lock()
            .expect("expectations")
            .push(expected_turn.map(|value| value.to_string()));
        let seen = self
            .cancel_sees_running
            .lock()
            .expect("sees")
            .clone()
            .or_else(|| self.running.lock().expect("running").clone());
        if let Some(seen) = seen {
            match expected_turn {
                Some(expected) if expected != seen => {
                    return Err(RpcFault::new(
                        RpcCode::NotAttached,
                        "the turn this request names is not running for this session/branch",
                    )
                    .with_data(json!({
                        "requestedTurnId": expected,
                        "runningTurnId": seen,
                    })));
                }
                _ => {}
            }
        }
        self.cancels.fetch_add(1, Ordering::SeqCst);
        Ok(CancelOutcome {
            turn_id: identity
                .turn_id
                .clone()
                .unwrap_or_else(|| "turn:stub".to_string()),
            ack_sequence: 3,
        })
    }

    fn running_turn(&self, _session: &str, _branch: &str) -> Option<String> {
        self.running.lock().expect("running").clone()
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

    /// The manual reconcile surface has its own end-to-end proof in
    /// `crates/pet-harness/tests/manual_reconcile.rs`; this stub only has to answer
    /// the port, not model the store.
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

    // This stub exists for handshake, submit, attach and lane behaviour; it serves
    // no history and no blobs. Those two surfaces have their own stub in
    // `tests/history_api.rs`, which is where the paging and reference rules are
    // exercised.
    fn list_sessions(
        &self,
        _profile_id: &str,
        _backend_id: &str,
        _after: Option<(&str, &str)>,
        _limit: u32,
    ) -> Result<Vec<pet_rpc::SessionSummaryData>, RpcFault> {
        Ok(Vec::new())
    }

    fn read_referenced_blob(
        &self,
        _profile_id: &str,
        _digest: &str,
    ) -> Result<Option<Vec<u8>>, RpcFault> {
        Ok(None)
    }

    fn compact_session<'a>(
        &'a self,
        session_id: &'a str,
        _branch_id: Option<&'a str>,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        let gate = self.compact.lock().expect("compact").take();
        Box::pin(async move {
            let Some(gate) = gate else {
                if self.compact_active.load(Ordering::SeqCst) > 0 {
                    return Ok(json!({
                        "kind": "sessionCompact",
                        "sessionId": session_id,
                        "status": "alreadyRunning",
                        "detail": "a manual compaction is already running for this session/branch",
                    }));
                }
                return Err(RpcFault::new(
                    RpcCode::MethodNotFound,
                    "this backend does not serve compaction",
                ));
            };
            struct Active<'b>(&'b AtomicU64);
            impl Drop for Active<'_> {
                fn drop(&mut self) {
                    self.0.fetch_sub(1, Ordering::SeqCst);
                }
            }
            self.compact_active.fetch_add(1, Ordering::SeqCst);
            let _active = Active(&self.compact_active);
            gate.started.notify_one();
            // Dropping this guard is the run being torn down: an abort on disconnect
            // must land here, or the model call behind the compaction is detached.
            struct Aborted(Arc<Notify>);
            impl Drop for Aborted {
                fn drop(&mut self) {
                    self.0.notify_one();
                }
            }
            let _aborted = Aborted(Arc::clone(&gate.dropped));
            gate.release.notified().await;
            Ok(gate.result.clone())
        })
    }

    fn begin_side_question(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        _requested_id: Option<&str>,
    ) -> Result<SideQuestionStart, RpcFault> {
        let Some(answer) = self
            .side_question_answer
            .lock()
            .expect("side question")
            .clone()
        else {
            return Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve side questions",
            ));
        };
        let side_question_id = format!("side-question:{}-1", session_id.replace(':', "-"));
        let question = question.to_string();
        Ok(SideQuestionStart {
            session_id: session_id.to_string(),
            branch_id: branch_id.unwrap_or("branch:b1").to_string(),
            side_question_id: side_question_id.clone(),
            registration_id: 1,
            run: Box::pin(async move {
                Ok(json!({
                    "kind": "sideQuestion",
                    "sideQuestionId": side_question_id,
                    "question": question,
                    "answer": answer,
                }))
            }),
        })
    }

    fn side_question_cancel(
        &self,
        _session_id: &str,
        _side_question_id: &str,
        _branch_id: Option<&str>,
    ) -> Result<Value, RpcFault> {
        self.side_question_cancels.fetch_add(1, Ordering::SeqCst);
        Ok(json!({"kind": "sideQuestionCancel", "cancelled": true}))
    }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn identity() -> Identity {
    Identity::new(
        "profile:stub",
        "instance:stub",
        7,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1")
}

fn event(sequence: u64, text: &str) -> EventEnvelope {
    let now = pet_kernel::time::now_rfc3339_millis();
    EventEnvelope {
        event_id: format!("event:e{sequence}"),
        schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
        category: Category::UserIntent,
        identity: identity(),
        sequence,
        watermark: Watermark::durable(&now, "tx-1", FsyncScope::ProcessKill).published(&now),
        recorded_at: now,
        payload: json!({
            "submissionId": format!("submission:s{sequence}"),
            "acceptanceReceiptRef": "receipt:r1",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": sha256_digest(text.as_bytes()),
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    }
}

struct Client<S = tokio::io::DuplexStream> {
    stream: S,
    buffer: Vec<u8>,
    next_id: u64,
}

impl<S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin> Client<S> {
    fn new(stream: S) -> Client<S> {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
        }
    }

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
    }

    async fn send_raw(&mut self, bytes: &[u8]) {
        self.stream.write_all(bytes).await.expect("write raw");
        self.stream.flush().await.expect("flush");
    }

    /// Reads one frame, or `None` when the peer closed.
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
            let mut chunk = [0u8; 4096];
            match tokio::time::timeout(Duration::from_secs(5), self.stream.read(&mut chunk)).await {
                Ok(Ok(0)) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
                Ok(Err(_)) => return None,
                Err(_) => return None,
            }
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await;
        loop {
            let Some(frame) = self.read_frame().await else {
                panic!("connection closed while waiting for {method}");
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
    }

    async fn hello(&mut self) -> Value {
        self.hello_features(vec![json!({"name":"events.durable","required":true})])
            .await
    }

    async fn hello_features(&mut self, features: Vec<Value>) -> Value {
        self.call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": features,
                "transport": "windows-named-pipe",
            }),
        )
        .await
    }
}

async fn start(limits: pet_rpc::Limits) -> (Arc<StubBackend>, Arc<Server>, Client) {
    let backend = StubBackend::new(limits);
    let server = Server::new(backend.clone());
    let client = connect(&server);
    (backend, server, client)
}

/// Opens another connection to the same server (a second client on one endpoint).
fn connect(server: &Arc<Server>) -> Client {
    let (server_side, client_side) = tokio::io::duplex(8 * 1024);
    let server_for_task = Arc::clone(server);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server_for_task, server_side).await;
    });
    Client::new(client_side)
}

fn durable_sequence(frame: &Value) -> u64 {
    frame["params"]["sequence"].as_u64().unwrap_or(0)
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn hello_negotiates_once_and_reports_limits() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let response = client.hello().await;
    let result = &response["result"];
    assert_eq!(result["kind"], "hello");
    assert_eq!(result["protocolVersion"], "ipc/1");
    assert_eq!(result["instanceId"], "instance:stub");
    assert_eq!(result["instanceEpoch"], 7);
    assert_eq!(result["endpointMode"], "windows-named-pipe");
    assert!(result["limits"]["maxFrameBytes"].is_number());
    assert!(result["featuresAccepted"]
        .as_array()
        .expect("accepted")
        .iter()
        .any(|feature| feature == "events.durable"));
    // Where the instance lives. Without these a client that reached the wrong root's
    // endpoint (the pipe name is `sha256(profileId)` only) has nothing to compare
    // against and writes into it (H0-W75-G5-LEGACY-14).
    assert_eq!(result["storeRoot"], "D:/stub/store");
    assert_eq!(result["workspaceRoot"], "D:/stub/workspace");
    assert_eq!(result["workspaceId"], "");
    assert_eq!(result["backendId"], "backend:local-harness");
    assert!(result["connectionId"].is_null(), "{result}");
    assert_eq!(result["serverPid"], std::process::id());
    assert!(result["serverStartedAt"].is_string());

    let second = client.hello().await;
    assert_eq!(second["error"]["code"], -32004);
    assert_eq!(second["error"]["errorName"], "hello_already_done");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_method_before_hello_is_refused_and_closes() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let response = client.call("ping", json!({})).await;
    assert_eq!(response["error"]["code"], -32003);
    assert_eq!(response["error"]["errorName"], "hello_required");
}

#[tokio::test(flavor = "multi_thread")]
async fn expect_instance_mismatch_and_epoch_change_are_distinct() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let response = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [],
                "transport": "windows-named-pipe",
                "expectInstance": {"instanceId": "instance:other", "instanceEpoch": 7},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32051);

    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let response = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [],
                "transport": "windows-named-pipe",
                "expectInstance": {"instanceId": "instance:stub", "instanceEpoch": 6},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32012);
    assert_eq!(response["error"]["errorName"], "epoch_changed");
}

#[tokio::test(flavor = "multi_thread")]
async fn submit_returns_the_receipt_and_a_resend_returns_the_same_one() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let params = json!({
        "identity": identity().to_value(),
        "submission": {"submissionId": "submission:sub1", "payload": {"text": "hello"}},
    });
    let first = client.call("session.submit", params.clone()).await;
    let receipt = &first["result"]["receipt"];
    assert_eq!(receipt["receiptId"], "receipt:sub1");
    assert_eq!(receipt["status"], "accepted");
    assert!(receipt.get("deliveryStatus").is_none());
    assert!(receipt.get("planRevision").is_none());
    assert_eq!(first["result"]["duplicateOf"], Value::Null);
    assert_eq!(backend.started_turns.load(Ordering::SeqCst), 1);

    let legacy: Receipt = serde_json::from_value(json!({
        "receiptId": "receipt:legacy",
        "acceptedSequence": 1,
        "acceptedAt": pet_kernel::time::now_rfc3339_millis(),
        "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text":"legacy"})).unwrap(),
        "status": "accepted"
    }))
    .expect("legacy receipt payload deserializes");
    assert_eq!(legacy.status, "accepted");
    assert!(legacy.delivery_status.is_none());
    assert!(legacy.plan_revision.is_none());

    let second = client.call("session.submit", params).await;
    assert_eq!(second["result"]["receipt"]["receiptId"], "receipt:sub1");
    assert_eq!(second["result"]["duplicateOf"], "receipt:sub1");
    assert_eq!(
        backend.started_turns.load(Ordering::SeqCst),
        1,
        "a resend must not start a second turn"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn plan_revision_feature_returns_delivery_status_receipt_object() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let hello = client
        .hello_features(vec![
            json!({"name":"events.durable","required":true}),
            json!({"name":"plan-revision-v1","required":true}),
        ])
        .await;
    assert!(hello["result"]["featuresAccepted"]
        .as_array()
        .unwrap()
        .iter()
        .any(|feature| feature == "plan-revision-v1"));
    let response = client.call("session.submit", json!({
        "identity": identity().to_value(),
        "submission": {"submissionId":"submission:revision-feature", "payload":{"text":"hello"}}
    })).await;
    assert_eq!(
        response["result"]["receipt"]["deliveryStatus"],
        json!({"status":"accepted","reason":null})
    );
    assert!(response["result"]["receipt"].get("planRevision").is_none());
}

#[tokio::test(flavor = "multi_thread")]
async fn a_refused_submission_runs_when_it_is_resent_after_the_branch_is_free() {
    // `evidence/45/D1-REAL-2026-11-13.md` §3f: the submission is accepted, then the
    // turn cannot start because a turn is still running on the branch. The client
    // gets `protocol_violation`, but the acceptance row survives. A resend used to be
    // answered `duplicateOf` and never started, so that message could never run.
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:previous"));
    let params = json!({
        "identity": identity().to_value(),
        "submission": {"submissionId": "submission:sub1", "payload": {"text": "hello"}},
    });
    let refused = client.call("session.submit", params.clone()).await;
    assert_eq!(refused["error"]["code"], -32002);
    assert_eq!(refused["error"]["errorName"], "protocol_violation");
    assert_eq!(backend.started_turns.load(Ordering::SeqCst), 0);
    let stored = backend
        .receipt_of("session:s1", "branch:b1", "submission:sub1")
        .expect("the acceptance outlives the refusal");
    assert!(
        stored.result_ref.is_none(),
        "no turn ever admitted this submission"
    );

    // The blocking turn ends; the client resends the very same submission.
    backend.set_running(None);
    let retry = client.call("session.submit", params.clone()).await;
    assert_eq!(retry["error"], Value::Null);
    assert_eq!(retry["result"]["receipt"]["receiptId"], "receipt:sub1");
    assert_eq!(retry["result"]["duplicateOf"], "receipt:sub1");
    assert_eq!(
        backend.started_turns.load(Ordering::SeqCst),
        1,
        "the resend of a never-started submission must start its turn"
    );
    assert_eq!(
        retry["result"]["receipt"]["turnId"], "turn:stub-sub1",
        "the answer must name the turn that took the submission (D1.5-3)"
    );

    // Once it has a turn, further resends are what they always were: no second turn.
    let third = client.call("session.submit", params).await;
    assert_eq!(third["result"]["duplicateOf"], "receipt:sub1");
    assert_eq!(backend.started_turns.load(Ordering::SeqCst), 1);
    // A resend of a submission that already ran answers from the stored acceptance
    // row, which has no turn: `turnId` is optional on purpose. The client that gets
    // no turn id scopes by the projection instead of inventing one.
    assert!(third["result"]["receipt"].get("turnId").is_none());
}

#[tokio::test]
async fn a_duplicate_that_crosses_the_terminal_returns_the_durable_receipt() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let submission = "submission:crossed-terminal";
    let payload = json!({"text":"already taken"});
    backend
        .accept(&identity(), submission, &payload, None)
        .unwrap();
    let response = client.call("session.submit", json!({"identity":identity().to_value(),"submission":{"submissionId":submission,"payload":payload}})).await;
    assert_eq!(
        response["result"]["receipt"]["resultRef"], "event:already-admitted",
        "{response}"
    );
    assert!(response["result"]["receipt"].get("turnId").is_none());
    assert_eq!(backend.started_turns.load(Ordering::SeqCst), 0);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_fresh_submit_names_the_turn_it_started() {
    // The one fact a submitting client cannot derive: which turn its submission
    // became. Without it `HarnessTurn` waited on whatever terminal the branch held —
    // i.e. the previous turn's (D1.5-3 §1).
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let result = client
        .call(
            "session.submit",
            json!({
                "identity": identity().to_value(),
                "submission": {"submissionId": "submission:sub-t1", "payload": {"text": "hi"}},
            }),
        )
        .await;
    assert_eq!(result["error"], Value::Null);
    assert_eq!(result["result"]["receipt"]["receiptId"], "receipt:sub-t1");
    assert_eq!(result["result"]["receipt"]["turnId"], "turn:stub-sub-t1");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_resend_of_an_unstarted_submission_waits_while_the_branch_is_busy() {
    // The other half of the same seam: a never-started submission resent while the
    // branch is still busy must not be pushed at the backend (that turn is refused)
    // and must not be retried in a loop. It answers `duplicateOf`, and the turn runs
    // on the next resend that finds the branch free.
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:previous"));
    let params = json!({
        "identity": identity().to_value(),
        "submission": {"submissionId": "submission:sub2", "payload": {"text": "second"}},
    });
    let refused = client.call("session.submit", params.clone()).await;
    assert_eq!(refused["error"]["code"], -32002);

    let resent = client.call("session.submit", params.clone()).await;
    assert_eq!(resent["error"], Value::Null);
    assert_eq!(resent["result"]["duplicateOf"], "receipt:sub2");
    assert_eq!(
        backend.started_turns.load(Ordering::SeqCst),
        0,
        "a busy branch is not a reason to start a turn for a queued submission"
    );

    backend.set_running(None);
    let later = client.call("session.submit", params).await;
    assert_eq!(later["result"]["duplicateOf"], "receipt:sub2");
    assert_eq!(backend.started_turns.load(Ordering::SeqCst), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_conflicting_resend_is_refused_with_the_dedup_key() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let base = json!({
        "identity": identity().to_value(),
        "submission": {"submissionId": "submission:sub1", "payload": {"text": "first"}},
    });
    client.call("session.submit", base).await;
    let conflicting = json!({
        "identity": identity().to_value(),
        "submission": {"submissionId": "submission:sub1", "payload": {"text": "second"}},
    });
    let response = client.call("session.submit", conflicting).await;
    assert_eq!(response["error"]["code"], -32602);
    assert_eq!(response["error"]["data"]["error"], "submission_conflict");
    assert_eq!(
        response["error"]["data"]["dedupKey"]["submissionId"],
        "submission:sub1"
    );
    assert!(response["error"]["data"]["originalReceiptId"].is_string());
}

#[tokio::test(flavor = "multi_thread")]
async fn attach_replays_then_delivers_live_events() {
    let (backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.push_event(event(1, "one"));
    backend.push_event(event(2, "two"));
    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    let result = &attach["result"];
    assert_eq!(result["kind"], "attach");
    assert_eq!(result["highWatermark"], 2);
    assert_eq!(
        result["replay"]["events"].as_array().expect("events").len(),
        2,
        "the replay covers (cursor, H]"
    );
    assert_eq!(result["resumeFrom"], 3);

    // Draining the replay frames is the client's job; each is a durable event.
    for expected in [1u64, 2] {
        let frame = client.read_frame().await.expect("replay frame");
        assert_eq!(frame["method"], "event");
        assert_eq!(frame["params"]["class"], "durable");
        assert_eq!(durable_sequence(&frame), expected);
    }

    let live = event(3, "three");
    backend.push_event(live.clone());
    server.fanout().durable(&live);
    let frame = client.read_frame().await.expect("live frame");
    assert_eq!(durable_sequence(&frame), 3);
    assert_eq!(frame["params"]["delivery"], "live");
}

#[tokio::test(flavor = "multi_thread")]
async fn attach_is_atomic_against_a_publish_during_the_handover() {
    let (backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.push_event(event(1, "one"));
    // The backend publishes sequence 2 from `high_watermark`, i.e. between the
    // moment a naive implementation would read H and the moment it subscribes.
    *backend.publish_on_high_watermark.lock().expect("hook") =
        Some((Arc::clone(&server), event(2, "two")));

    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let result = &attach["result"];
    let high_watermark = result["highWatermark"].as_u64().expect("H");
    let replayed = result["replay"]["events"]
        .as_array()
        .expect("replay")
        .iter()
        .map(|frame| frame["sequence"].as_u64().expect("sequence"))
        .collect::<Vec<_>>();
    // Whatever H turned out to be, the live delivery must continue exactly at
    // H+1: that is the promise `resumeFrom` makes.
    assert_eq!(result["resumeFrom"].as_u64(), Some(high_watermark + 1));

    let mut seen: Vec<u64> = replayed.clone();
    while seen.len() < 2 {
        // Duplicate frames are allowed (at-least-once); gaps are not.
        let Some(frame) = client.read_frame().await else {
            break;
        };
        if frame["method"] == "event" {
            let sequence = durable_sequence(&frame);
            if !seen.contains(&sequence) {
                seen.push(sequence);
            }
        }
    }
    seen.sort_unstable();
    assert_eq!(
        seen,
        vec![1, 2],
        "no event may fall between replay and live"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn event_fetch_pages_and_reports_exhaustion() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    for sequence in 1..=3 {
        backend.push_event(event(sequence, "x"));
    }
    let response = client
        .call(
            "event.fetch",
            json!({
                "identity": identity().to_value(),
                "fromSequence": 1,
                "toSequence": null,
                "limitEvents": 2,
                "instance": {"instanceId": "instance:stub", "instanceEpoch": 7},
            }),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["kind"], "fetch");
    assert_eq!(result["events"].as_array().expect("events").len(), 2);
    assert_eq!(result["nextSequence"], 3);
    assert_eq!(result["highWatermark"], 3);
    assert_eq!(result["exhausted"], false);
}

#[tokio::test(flavor = "multi_thread")]
async fn event_fetch_pages_by_bytes_without_crossing_the_frame_limit() {
    let mut limits = pet_rpc::Limits::test_small();
    limits.max_frame_bytes = 4096;
    let (backend, _server, mut client) = start(limits).await;
    client.hello().await;
    for sequence in 1..=4 {
        backend.push_event(event(sequence, &"x".repeat(1500)));
    }

    let mut from = 1;
    let mut seen = Vec::new();
    for _ in 0..6 {
        let response = client
            .call(
                "event.fetch",
                json!({
                    "identity": identity().to_value(),
                    "fromSequence": from,
                    "toSequence": null,
                    "limitEvents": 1000,
                    "instance": {"instanceId": "instance:stub", "instanceEpoch": 7},
                }),
            )
            .await;
        let result = &response["result"];
        assert_eq!(result["kind"], "fetch", "{response}");
        let events = result["events"].as_array().expect("events");
        assert!(
            !events.is_empty(),
            "every nonterminal page advances: {response}"
        );
        seen.extend(
            events
                .iter()
                .map(|row| row["sequence"].as_u64().expect("sequence")),
        );
        from = result["nextSequence"].as_u64().expect("nextSequence");
        if result["exhausted"].as_bool() == Some(true) {
            break;
        }
    }
    assert_eq!(seen, [1, 2, 3, 4]);
    assert_eq!(from, 5);
}

#[tokio::test(flavor = "multi_thread")]
async fn event_fetch_rejects_mixed_coordinate_modes() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    for (fields, rejected) in [
        (json!({"canonical":true,"fromSequence":1}), true),
        (
            json!({"canonical":true,"fromSequence":1,"beforeSequence":3}),
            true,
        ),
        (json!({"fromSequence":1,"beforeSequence":3}), true),
        (
            json!({"canonical":false,"fromSequence":1,"beforeSequence":3}),
            true,
        ),
        (json!({"canonical":true,"toSequence":3}), true),
        (json!({"fromSequence":1}), false),
    ] {
        let mut params = json!({"identity":identity().to_value(),"limitEvents":2,
            "instance":{"instanceId":"instance:stub","instanceEpoch":7}});
        params
            .as_object_mut()
            .unwrap()
            .extend(fields.as_object().unwrap().clone());
        let response = client.call("event.fetch", params).await;
        if rejected {
            assert_eq!(response["error"]["code"], -32602, "{response}");
        } else {
            assert_eq!(response["result"]["kind"], "fetch", "{response}");
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_is_acknowledged_without_claiming_quiescence() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let response = client
        .call(
            "turn.cancel",
            json!({"identity": identity().to_value(), "reason": "user_stop"}),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["kind"], "cancel");
    assert_eq!(result["cancelRequested"], true);
    assert_eq!(result["ackSequence"], 3);
    assert_eq!(
        result["quiescent"], false,
        "a cancel ack never claims the execution stopped"
    );
    assert_eq!(backend.cancels.load(Ordering::SeqCst), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stale_stop_does_not_reach_the_new_turn() {
    // The wire identity may name the turn the caller is stopping
    // (`ipc.schema.json::$defs/identity.turnId`). Delivering a stop for the finished
    // turn to whatever runs now is a cross-turn side effect: the operator pressed
    // stop on a turn that is already over.
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:t2"));
    let stale = identity(); // turn:t1 — the turn the caller was watching
    assert_eq!(stale.turn_id.as_deref(), Some("turn:t1"));
    let response = client
        .call(
            "turn.cancel",
            json!({"identity": stale.to_value(), "reason": "user_stop"}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32042);
    assert_eq!(response["error"]["errorName"], "not_attached");
    assert_eq!(response["error"]["data"]["requestedTurnId"], "turn:t1");
    assert_eq!(response["error"]["data"]["runningTurnId"], "turn:t2");
    assert_eq!(
        backend.cancels.load(Ordering::SeqCst),
        0,
        "a stop aimed at a finished turn must not reach the running one"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stop_that_names_the_running_turn_is_delivered() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:t1"));
    let response = client
        .call(
            "turn.cancel",
            json!({"identity": identity().to_value(), "reason": "user_stop"}),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["kind"], "cancel");
    assert_eq!(result["turnId"], "turn:t1");
    assert_eq!(backend.cancels.load(Ordering::SeqCst), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stop_without_a_turn_id_still_means_this_branch() {
    // The product sends `turn.cancel` with a branch identity today; scoping the
    // request to a turn must not turn that into a refusal.
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:t2"));
    let mut branch_wide = identity();
    branch_wide.turn_id = None;
    let response = client
        .call(
            "turn.cancel",
            json!({"identity": branch_wide.to_value(), "reason": "user_stop"}),
        )
        .await;
    assert_eq!(response["result"]["kind"], "cancel");
    assert_eq!(backend.cancels.load(Ordering::SeqCst), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_malformed_frame_is_a_parse_error_and_closes_the_connection() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    client.send_raw(b"{not json}\n").await;
    let frame = client.read_frame().await.expect("error frame");
    assert_eq!(frame["error"]["code"], -32700);
    assert!(
        client.read_frame().await.is_none(),
        "the connection must close after a terminal framing error"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_batch_array_is_refused_as_an_invalid_request() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    client
        .send_raw(b"[{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\",\"params\":{}}]\n")
        .await;
    let frame = client.read_frame().await.expect("error frame");
    assert_eq!(frame["error"]["code"], -32600);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_durable_overflow_closes_the_connection_instead_of_dropping_events() {
    let mut limits = pet_rpc::Limits::test_small();
    limits.reliable_queue_frames = 2;
    let (backend, server, mut client) = start(limits).await;
    client.hello().await;
    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(attach["result"]["kind"], "attach");

    // The client stops reading; the server keeps publishing durables.
    for sequence in 1..=40 {
        let event = event(sequence, "payload");
        backend.push_event(event.clone());
        server.fanout().durable(&event);
    }
    // Read only after the backlog exists: the reliable lane overflows and the
    // server must say so and close, not silently drop a durable frame.
    let mut saw_overflow = false;
    let mut seen_sequences = Vec::new();
    while let Some(frame) = client.read_frame().await {
        if frame["method"] == "event" && frame["params"]["class"] == "durable" {
            seen_sequences.push(durable_sequence(&frame));
        }
        if frame["method"] == "server.notice" && frame["params"]["kind"] == "durable_overflow" {
            saw_overflow = true;
        }
    }
    assert!(saw_overflow, "expected a durable_overflow notice");
    assert!(
        seen_sequences.len() < 40,
        "the client did not receive everything, which is why the notice is required"
    );
    // Nothing was lost: event.fetch can still page the whole history.
    assert_eq!(backend.events().len(), 40);
}

struct PausedWriter<W>(
    W,
    Arc<std::sync::atomic::AtomicBool>,
    Arc<tokio::sync::Notify>,
);

impl<W: tokio::io::AsyncWrite + Unpin> tokio::io::AsyncWrite for PausedWriter<W> {
    fn poll_write(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
        bytes: &[u8],
    ) -> std::task::Poll<std::io::Result<usize>> {
        if self.1.load(Ordering::SeqCst) {
            self.2.notify_one();
            return std::task::Poll::Pending;
        }
        std::pin::Pin::new(&mut self.0).poll_write(cx, bytes)
    }

    fn poll_flush(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.0).poll_flush(cx)
    }

    fn poll_shutdown(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<std::io::Result<()>> {
        std::pin::Pin::new(&mut self.0).poll_shutdown(cx)
    }
}

#[tokio::test]
async fn history_overflow_closes_and_releases_buffer_accounting() {
    for (control, reliable) in [(0, 2), (64, 0), (64, 2)] {
        exercise_history_overflow(control, reliable).await;
    }
}

async fn exercise_history_overflow(control: u64, reliable: u64) {
    let mut limits = pet_rpc::Limits::test_small();
    limits.reliable_queue_frames = 2;
    let backend = StubBackend::new(limits);
    let server = Server::new(backend.clone());
    let (peer, stream) = tokio::io::duplex(8 * 1024);
    let paused = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let read = Arc::clone(&paused);
    let blocked = Arc::new(tokio::sync::Notify::new());
    let signal = Arc::clone(&blocked);
    let (reader, writer) = tokio::io::split(peer);
    let owner = Arc::clone(&server);
    tokio::spawn(async move {
        pet_rpc::server::Connection::run_public(owner, reader, PausedWriter(writer, read, signal))
            .await
            .unwrap();
    });
    let mut slow = Client::new(stream);
    slow.hello().await;
    let attached = attach_session(&mut slow, "session:s1").await;
    assert_eq!(attached["result"]["kind"], "attach");
    let mut writer = connect(&server);
    writer.hello().await;
    paused.store(true, Ordering::SeqCst);
    let first = event(1, "payload");
    backend.push_event(first.clone());
    server.fanout().durable(&first);
    tokio::time::timeout(Duration::from_secs(2), blocked.notified())
        .await
        .expect("the writer must be parked in its first write");
    for sequence in 2..=reliable + 1 {
        let published = event(sequence, "payload");
        backend.push_event(published.clone());
        server.fanout().durable(&published);
    }
    for id in 1..=control {
        slow.send(&json!({"jsonrpc":"2.0","id":100+id,"method":"ping","params":{}}))
            .await;
    }
    let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
    loop {
        let diagnostics = writer.call("diagnostics.query", json!({})).await;
        if diagnostics["result"]["counters"]["queuedFrames"] == 1 + reliable + control {
            break;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "queues did not reach the barrier: {diagnostics}"
        );
    }
    let reply = writer
        .call(
            "history.invalidate",
            json!({"identity":identity().to_value(),"mode":"clear"}),
        )
        .await;
    assert_eq!(reply["result"]["invalidated"], true);
    if reliable == 0 {
        slow.send(&json!({"jsonrpc":"2.0","id":200,"method":"ping","params":{}}))
            .await;
    }
    let mut raw = Vec::new();
    tokio::time::timeout(Duration::from_secs(2), slow.stream.read_to_end(&mut raw))
        .await
        .expect("history notice overflow closes the underlying stream")
        .unwrap();
    let diagnostics = writer.call("diagnostics.query", json!({})).await;
    assert_eq!(diagnostics["result"]["counters"]["connections"], 1);
    assert_eq!(diagnostics["result"]["counters"]["queuedFrames"], 0);
    assert_eq!(diagnostics["result"]["counters"]["queuedBytes"], 0);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_slow_client_gets_a_snapshot_so_no_text_is_lost() {
    let (backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    let _ = backend;
    let mut full_text = String::new();
    for index in 0..40 {
        let delta = format!("chunk{index};");
        full_text.push_str(&delta);
        server.fanout().display(pet_rpc::DisplayFanout {
            identity: identity(),
            stream: pet_rpc::DisplayStream::AssistantText,
            purpose: pet_rpc::DisplayPurpose::Answer,
            revision: index + 1,
            replace: false,
            delta,
            full_text: full_text.clone(),
            complete: index == 39,
        });
    }

    // Reassemble like a client: apply a delta only when it is the next revision,
    // otherwise wait for a snapshot. The result must equal the durable text.
    let mut applied = 0u64;
    let mut rendered = String::new();
    let mut saw_complete = false;
    let mut snapshots = 0u64;
    while let Some(frame) = client.read_frame().await {
        if frame["method"] != "event" || frame["params"]["class"] != "display" {
            continue;
        }
        let mode = frame["params"]["mode"].as_str().unwrap_or_default();
        let revision = frame["params"]["revision"].as_u64().unwrap_or(0);
        let text = frame["params"]["text"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        if mode == "snapshot" {
            snapshots += 1;
            rendered = text;
            applied = revision;
        } else if revision == applied + 1 {
            rendered.push_str(&text);
            applied = revision;
        }
        if frame["params"]["complete"].as_bool().unwrap_or(false) {
            saw_complete = true;
            break;
        }
    }
    assert!(saw_complete, "the stream must end with a complete frame");
    assert_eq!(rendered, full_text, "no character may be lost");
    assert!(
        snapshots >= 1,
        "coalescing happened, so at least one frame must have been a snapshot"
    );
}

/// Reads the next display frame (skipping anything else on the lane) so a test can push a
/// second update only after the first one left the lane — otherwise the lane coalesces the
/// two into one snapshot and the second purpose would never reach the wire on its own.
async fn next_display_frame<S>(client: &mut Client<S>) -> Value
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
{
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    loop {
        let frame = tokio::time::timeout_at(deadline, client.read_frame())
            .await
            .expect("the display lane must deliver the update")
            .expect("the connection must stay open");
        if frame["method"] == "event" && frame["params"]["class"] == "display" {
            return frame;
        }
    }
}

/// A display frame says **what the request behind its text was asked for**, and the two
/// values are distinguishable on the wire.
///
/// Why it has to be on the frame at all: a compaction's summary and an answer are both
/// `assistant_text` from the same model on the same channel, byte-for-byte
/// indistinguishable. A client that accumulates every `assistant_text` delta into the
/// assistant body therefore shows the summariser's words as the agent's own, and then
/// compares that draft with the durable body — which never contained the summary — and
/// reports a mismatch on every turn that compacted its history.
#[tokio::test(flavor = "multi_thread")]
async fn a_display_frame_states_what_the_request_behind_it_was_asked_for() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    server.fanout().display(pet_rpc::DisplayFanout {
        identity: identity(),
        stream: pet_rpc::DisplayStream::AssistantText,
        purpose: pet_rpc::DisplayPurpose::Answer,
        revision: 1,
        replace: false,
        delta: "the answer".to_string(),
        full_text: "the answer".to_string(),
        complete: false,
    });
    let answer = next_display_frame(&mut client).await;
    assert_eq!(
        answer["params"]["purpose"],
        json!("answer"),
        "the round's own text is the agent speaking: {answer}"
    );
    // The same stream, the same shape, the other purpose: only the fact the loop states
    // separates them, so what a client keys on must be this field and not the text.
    server.fanout().display(pet_rpc::DisplayFanout {
        identity: identity(),
        stream: pet_rpc::DisplayStream::AssistantText,
        purpose: pet_rpc::DisplayPurpose::CompactionSummary,
        revision: 2,
        replace: false,
        delta: "{\"unfinished\":[\"the cut's words\"]}".to_string(),
        full_text: "the answer{\"unfinished\":[\"the cut's words\"]}".to_string(),
        complete: false,
    });
    let summary = next_display_frame(&mut client).await;
    assert_eq!(
        summary["params"]["purpose"],
        json!("compactionSummary"),
        "a summary states its purpose or the client cannot tell it apart: {summary}"
    );
    assert_eq!(summary["params"]["stream"], json!("assistant_text"));
}

/// Reads display frames until the server answers `ping`. Used by the two budget tests
/// below: a ping response proves the connection survived the flood, and it ends the
/// read loop without waiting out the idle timeout.
async fn drain_display_until_ping<S>(client: &mut Client<S>) -> Vec<Value>
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
{
    let ping_id = client.next_id;
    client.next_id += 1;
    client
        .send(&json!({
            "jsonrpc": "2.0",
            "id": ping_id,
            "method": "ping",
            "params": {},
        }))
        .await;
    let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
    let mut display = Vec::new();
    loop {
        let frame = tokio::time::timeout_at(deadline, client.read_frame())
            .await
            .expect("the server must answer the ping after a display flood")
            .expect("the connection must stay open");
        if frame.get("id") == Some(&json!(ping_id)) {
            return display;
        }
        if frame["method"] == "event" && frame["params"]["class"] == "display" {
            display.push(frame);
        }
    }
}

fn display_text(frame: &Value) -> &str {
    frame["params"]["text"].as_str().unwrap_or_default()
}

/// `droppableBytes` is the lane's queue bound, so a snapshot that alone exceeds it can
/// never be admitted. Admitting it anyway is what put more than the budget in the lane
/// in a single step.
#[tokio::test(flavor = "multi_thread")]
async fn a_display_snapshot_bigger_than_the_lane_budget_is_never_queued() {
    let mut limits = pet_rpc::Limits::test_small();
    limits.droppable_bytes = 4 * 1024;
    limits.max_display_snapshot_bytes = 4 * 1024;
    let (_backend, server, mut client) = start(limits).await;
    client.hello().await;
    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(attach["result"]["kind"], "attach");

    let oversize = "z".repeat(8 * 1024);
    server.fanout().display(pet_rpc::DisplayFanout {
        identity: identity(),
        stream: pet_rpc::DisplayStream::AssistantText,
        purpose: pet_rpc::DisplayPurpose::Answer,
        revision: 1,
        replace: false,
        delta: oversize.clone(),
        full_text: oversize,
        complete: true,
    });

    let frames = drain_display_until_ping(&mut client).await;
    assert!(
        frames.is_empty(),
        "the lane refused the snapshot, so nothing may be written for it: {:?}",
        frames
            .iter()
            .map(|frame| display_text(frame).len())
            .collect::<Vec<_>>()
    );
}

/// The writer-behind case: one key receives a growing `full_text` faster than the
/// client reads it. Coalescing replaces the same key, so the lane must hold one bounded
/// snapshot, not the whole transcript.
#[tokio::test(flavor = "multi_thread")]
async fn a_growing_display_stream_never_exceeds_the_lane_budget() {
    const CAP: usize = 8 * 1024;
    let mut limits = pet_rpc::Limits::test_small();
    limits.droppable_bytes = CAP as u64;
    limits.max_display_snapshot_bytes = CAP as u64;
    let (_backend, server, mut client) = start(limits).await;
    client.hello().await;
    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(attach["result"]["kind"], "attach");

    // The client does not read while the stream grows: the writer falls behind and the
    // lane has to coalesce instead of accumulating every revision.
    const REVISIONS: u64 = 200;
    let mut full_text = String::new();
    for revision in 1..=REVISIONS {
        let delta = format!("{revision}:{};", "x".repeat(180));
        full_text.push_str(&delta);
        server.fanout().display(pet_rpc::DisplayFanout {
            identity: identity(),
            stream: pet_rpc::DisplayStream::AssistantText,
            purpose: pet_rpc::DisplayPurpose::Answer,
            revision,
            replace: false,
            delta,
            full_text: full_text.clone(),
            complete: false,
        });
        if revision % 8 == 0 {
            tokio::task::yield_now().await;
        }
    }

    let frames = drain_display_until_ping(&mut client).await;
    assert!(
        !frames.is_empty(),
        "the stream must still be displayed, not dropped on the floor"
    );
    let longest = frames
        .iter()
        .map(|frame| display_text(frame).len())
        .max()
        .unwrap_or(0);
    assert!(
        longest <= CAP,
        "a display frame carried {longest} bytes into a {CAP}-byte lane budget"
    );
    assert!(
        frames.len() < REVISIONS as usize,
        "the flood was coalesced, so far fewer frames than revisions must arrive"
    );
    assert!(
        frames.iter().any(|frame| {
            frame["params"]["droppedSinceLast"].as_u64().unwrap_or(0) > 0
                && frame["params"]["mode"].as_str() == Some("snapshot")
        }),
        "a coalesced frame must say so and carry a snapshot, not a delta with a hole"
    );
}

/// A malformed cursor is not an empty cursor. Required fields and their types are part of
/// the attach contract; accepting them as zero or an empty id silently turns a client bug
/// into an unprompted full replay and can bypass the instance/epoch checks.
#[tokio::test(flavor = "multi_thread")]
async fn malformed_attach_cursors_are_rejected_instead_of_replaying() {
    for cursor in [
        json!({"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": 7}),
        json!({"mode": "not-a-mode", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0}),
        json!({"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": "7", "sequence": 0}),
        json!({"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": 0, "sequence": 0}),
        json!({"mode": "resume", "instanceId": 7, "instanceEpoch": 7, "sequence": 0}),
        json!({"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": "0"}),
        json!({"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0, "unexpected": true}),
    ] {
        let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
        client.hello().await;
        let response = client
            .call(
                "session.attach",
                json!({
                    "identity": identity().to_value(),
                    "cursor": cursor,
                    "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
                }),
            )
            .await;
        assert_eq!(response["error"]["code"], -32602, "{cursor}");
        assert!(
            response.get("result").is_none(),
            "a malformed cursor must not produce an attach result: {response}"
        );
    }
}

/// Cursor validation does not make the rest of attach permissive: subscription, guard and
/// the top-level object have the same closed shapes. A bad value must not silently reduce
/// the subscription the client asked for.
#[tokio::test(flavor = "multi_thread")]
async fn malformed_attach_subscriptions_and_guards_are_rejected() {
    let valid_subscription = json!({"wantDisplay": false, "streams": [], "wantDiagnostics": false});
    for (subscription, guard, extra) in [
        (json!({"streams": []}), json!({}), json!({})),
        (
            json!({"wantDisplay": "yes", "streams": []}),
            json!({}),
            json!({}),
        ),
        (json!({"wantDisplay": false}), json!({}), json!({})),
        (
            json!({"wantDisplay": false, "streams": ["not-a-stream"]}),
            json!({}),
            json!({}),
        ),
        (
            json!({"wantDisplay": false, "streams": [], "wantDiagnostics": "yes"}),
            json!({}),
            json!({}),
        ),
        (
            json!({"wantDisplay": false, "streams": [], "unexpected": true}),
            json!({}),
            json!({}),
        ),
        (
            valid_subscription.clone(),
            json!({"replayLimitEvents": "1"}),
            json!({}),
        ),
        (
            valid_subscription.clone(),
            json!({"unexpected": 1}),
            json!({}),
        ),
        (valid_subscription.clone(), json!([]), json!({})),
        (
            valid_subscription.clone(),
            json!({}),
            json!({"unexpected": true}),
        ),
    ] {
        let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
        client.hello().await;
        let mut params = json!({
            "identity": identity().to_value(),
            "cursor": {"mode": "resume", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
            "subscription": subscription,
            "guard": guard,
        });
        params["unexpected"] = extra;
        let response = client.call("session.attach", params).await;
        assert_eq!(response["error"]["code"], -32602, "{response}");
        assert!(response.get("result").is_none(), "{response}");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cursor_from_the_future_is_rejected_not_replayed() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.push_event(event(1, "one"));
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 5},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32013);
    assert_eq!(response["error"]["errorName"], "cursor_from_future");
}

/// A cursor ahead of what was published is not a client that needs history: it is a
/// client that holds a snapshot from somewhere else (another instance, a resumed
/// session, a client bug). Replaying from zero would hand it a past it did not ask for
/// and hide the mismatch; the refusal has to say what the watermark actually was, so
/// the client can reason about its own state instead of guessing.
#[tokio::test(flavor = "multi_thread")]
async fn a_cursor_from_the_future_reports_the_watermark_it_overshot() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.push_event(event(1, "one"));
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                // The client claims it has seen through 5; the store published 1.
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 5},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32013);
    assert_eq!(response["error"]["errorName"], "cursor_from_future");
    assert_eq!(
        response["error"]["data"]["highWatermark"], 1,
        "the refusal has to carry the watermark the cursor overshot: {response}"
    );
    assert!(
        response.get("result").is_none(),
        "a refused attach must not also answer with a replay: {response}"
    );
}

/// The other end of the same question: a cursor below the retention floor cannot be
/// served, and pretending otherwise would either silently replay from the beginning or
/// silently skip what was pruned. Both lose events without saying so.
#[tokio::test(flavor = "multi_thread")]
async fn a_cursor_below_the_retention_floor_reports_the_floor() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    for sequence in 1..=5 {
        backend.push_event(event(sequence, "note"));
    }
    backend.prune_below(4);
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                // Through 1 means the client still needs 2, and 2 and 3 are gone.
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 1},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32010);
    assert_eq!(response["error"]["errorName"], "cursor_expired");
    assert_eq!(
        response["error"]["data"]["oldestAvailableSequence"], 4,
        "the refusal has to carry the floor, so the client knows what it can still get: \
         {response}"
    );
    assert_eq!(
        response["error"]["data"]["resync"], "full_required",
        "ipc-v1 §8 U5/U6: every refusal tells the client to resync from H: {response}"
    );
    assert_eq!(
        response["error"]["data"]["retention"]["retentionEvents"], 10_000,
        "U1: the refusal carries the policy that produced the floor, not just a number: \
         {response}"
    );
    assert!(
        response.get("result").is_none(),
        "a cursor that cannot be served must not be answered with a partial replay: \
         {response}"
    );
}

/// The positive control for both refusals: the very same attach succeeds when the cursor
/// *can* be served. It sits one sequence below the floor on purpose — the boundary is
/// `cursor + 1 == oldest`, which must be served, not refused.
#[tokio::test(flavor = "multi_thread")]
async fn a_cursor_at_the_edge_of_the_retention_floor_still_replays() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    for sequence in 1..=5 {
        backend.push_event(event(sequence, "note"));
    }
    backend.prune_below(3);
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                // Through 2 means the client needs 3, which is exactly what is kept.
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 2},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let result = &response["result"];
    assert_eq!(result["kind"], "attach", "{response}");
    assert_eq!(result["highWatermark"], 5, "{response}");
    let replayed: Vec<u64> = result["replay"]["events"]
        .as_array()
        .expect("replay")
        .iter()
        .map(|frame| frame["sequence"].as_u64().expect("sequence"))
        .collect();
    assert_eq!(
        replayed,
        vec![3, 4, 5],
        "a servable cursor replays exactly what the client is missing"
    );
    assert_eq!(result["resumeFrom"], 6);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_approval_request_reaches_the_client_and_its_answer_resolves_the_waiter() {
    let (backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    let _ = backend;
    client.hello().await;
    client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let fanout = server.fanout();
    let request = ApprovalFanoutRequest {
        delegation: None,
        identity: identity(),
        request_id: "request:perm-1".to_string(),
        operation_id: "operation:op1".to_string(),
        approval_revision: 1,
        expires_at: pet_kernel::time::format_rfc3339_millis(
            pet_kernel::time::now_epoch_millis() + 10_000,
        ),
        target_digest: sha256_digest(b"args"),
        summary: "fs.write on C:/work/a.txt".to_string(),
        tool_name: "fs.write".to_string(),
        normalized_target: "C:/work/a.txt".to_string(),
    };
    let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
    let notification = client.read_frame().await.expect("approval.request");
    assert_eq!(notification["method"], "approval.request");
    assert_eq!(notification["params"]["options"][0], "allow");
    let notification_id = notification["params"]["notificationId"]
        .as_str()
        .expect("notification id")
        .to_string();

    let response = client
        .call(
            "approval.respond",
            json!({
                "identity": identity()
                    .with_operation("operation:op1")
                    .with_request("request:perm-1")
                    .to_value(),
                "requestId": "request:perm-1",
                "decision": "allow",
                "approvalRevision": 1,
                "targetDigest": sha256_digest(b"args"),
            }),
        )
        .await;
    assert_eq!(response["result"]["kind"], "approval", "{response}");
    assert_eq!(response["result"]["resolved"], true);
    let reply = waiter.await.expect("waiter joins");
    assert_eq!(reply.decision, ApprovalFanoutDecision::Allow);

    // A second answer for the same request is not pending any more.
    let again = client
        .call(
            "approval.respond",
            json!({
                "identity": identity()
                    .with_operation("operation:op1")
                    .with_request("request:perm-1")
                    .to_value(),
                "requestId": "request:perm-1",
                "decision": "deny",
                "approvalRevision": 1,
                "targetDigest": sha256_digest(b"args"),
            }),
        )
        .await;
    assert_eq!(again["error"]["code"], -32043);
    let _ = notification_id;
}

#[tokio::test(flavor = "multi_thread")]
async fn diagnostics_reports_the_live_connection_and_the_known_sessions() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    // Two sessions are known to this endpoint: one from an attach, one from a
    // submit. `connections` must count this live connection — a hard-coded zero
    // is what the black-box acceptance caught.
    client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let mut second = identity();
    second.session_id = "session:s2".to_string();
    client
        .call(
            "session.attach",
            json!({
                "identity": second.to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let diagnostics = client
        .call("diagnostics.query", json!({"scope": "instance"}))
        .await;
    let counters = &diagnostics["result"]["counters"];
    assert!(
        counters["connections"].as_u64().unwrap_or(0) >= 1,
        "a live connection must be counted: {diagnostics}"
    );
    assert_eq!(
        counters["sessions"].as_u64(),
        Some(2),
        "sessions counts distinct session ids known to the endpoint: {diagnostics}"
    );
    assert_eq!(
        counters["subscriptions"].as_u64(),
        Some(2),
        "both subscriptions are live: {diagnostics}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn detach_uses_the_contract_shape_and_stops_delivery() {
    let (backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let subscription_id = attach["result"]["subscriptionId"]
        .as_str()
        .expect("subscription id")
        .to_string();

    // ipc/1 `detachParams` is exactly {subscriptionId, reason}: no identity.
    let detach = client
        .call(
            "session.detach",
            json!({"subscriptionId": subscription_id, "reason": "client_switch"}),
        )
        .await;
    assert!(
        detach.get("error").is_none(),
        "a contract-shaped detach must succeed: {detach}"
    );
    let result = &detach["result"];
    assert_eq!(result["kind"], "detach");
    assert_eq!(result["subscriptionId"], subscription_id.as_str());
    assert_eq!(result["detached"], true);
    let keys: Vec<&String> = result.as_object().expect("object").keys().collect();
    assert_eq!(
        keys,
        vec!["detached", "kind", "subscriptionId"],
        "detachResult is additionalProperties=false: {result}"
    );

    // After detach the connection must not receive that session's events.
    let event = event(1, "after-detach");
    backend.push_event(event.clone());
    server.fanout().durable(&event);
    let frame = tokio::time::timeout(Duration::from_millis(300), client.read_frame()).await;
    assert!(
        frame.is_err(),
        "a detached subscription must stop receiving durables, got {frame:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn detach_refuses_an_unknown_subscription() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let detach = client
        .call(
            "session.detach",
            json!({"subscriptionId": "subscription:never-existed", "reason": "idle"}),
        )
        .await;
    assert_eq!(
        detach["error"]["code"], -32042,
        "an unknown subscription is not attached: {detach}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn detach_refuses_a_subscription_owned_by_another_connection() {
    let (backend, server, mut first_client) = start(pet_rpc::Limits::default()).await;
    first_client.hello().await;
    let attach = first_client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let subscription_id = attach["result"]["subscriptionId"]
        .as_str()
        .expect("subscription id")
        .to_string();

    let mut second_client = connect(&server);
    second_client.hello().await;
    let detach = second_client
        .call(
            "session.detach",
            json!({"subscriptionId": subscription_id, "reason": "error"}),
        )
        .await;
    assert_eq!(
        detach["error"]["code"], -32041,
        "another connection must not cancel this subscription: {detach}"
    );

    // The owner is untouched.
    let event = event(1, "still-subscribed");
    backend.push_event(event.clone());
    server.fanout().durable(&event);
    let frame = tokio::time::timeout(Duration::from_secs(2), first_client.read_frame())
        .await
        .expect("the owner still receives its event")
        .expect("frame");
    assert_eq!(frame["method"], "event");
}

/// # D1 regression: subscription ids are identities, not slot numbers
///
/// The id used to be `subscription:<session>-<live count + 1>`. A detach lowered the
/// count, the next attach minted an id a *live* subscription on another connection
/// still held, and `HashMap::insert` replaced it: that client kept its handle and simply
/// stopped receiving frames, with `damagedSubscriptions` still 0.
#[tokio::test(flavor = "multi_thread")]
async fn a_detach_does_not_free_a_live_subscription_id_for_the_next_attach() {
    let (_backend, server, mut first) = start(pet_rpc::Limits::default()).await;
    first.hello().await;
    let mut second = connect(&server);
    second.hello().await;

    async fn attach(client: &mut Client, session: &str) -> Value {
        let identity = json!({
            "profileId": "profile:stub",
            "instanceId": "instance:stub",
            "instanceEpoch": 7,
            "backendId": "backend:local-harness",
            "sessionId": session,
            "branchId": "branch:b1",
        });
        client
            .call(
                "session.attach",
                json!({
                    "identity": identity,
                    "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                    "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
                }),
            )
            .await
    }

    let first_id = attach(&mut first, "session:s1").await["result"]["subscriptionId"]
        .as_str()
        .expect("id")
        .to_string();
    let second_id = attach(&mut second, "session:s1").await["result"]["subscriptionId"]
        .as_str()
        .expect("id")
        .to_string();
    assert_ne!(first_id, second_id, "two live subscriptions need two ids");

    // Second leaves; the registry drops to one entry.
    let detach = json!({"subscriptionId": second_id, "reason": "client_switch"});
    let response = second.call("session.detach", detach).await;
    assert_eq!(response["result"]["kind"], "detach", "{response}");

    // A new attach must not mint the id the departed subscription used.
    let third_id = attach(&mut second, "session:s1").await["result"]["subscriptionId"]
        .as_str()
        .expect("id")
        .to_string();
    assert_ne!(
        third_id, second_id,
        "the id of a detached subscription must not be handed out again"
    );

    // Both live subscriptions still receive a published event.
    let event = event(1, "hello");
    server.fanout().durable(&event);
    for (label, client) in [("first", &mut first), ("second", &mut second)] {
        let frame = client.read_frame().await.expect("durable frame");
        assert_eq!(frame["method"], "event", "{label}: {frame}");
        assert_eq!(frame["params"]["envelope"]["sequence"], 1, "{label}");
    }
}

/// # D2 regression: the entry leaves with the waiting future
///
/// The loop cancels an approval wait with `tokio::select!`, which drops the
/// `request_approval` future. The entry stayed in the registry, and after
/// `maxPendingApprovals` (32) such cancels every later approval was denied without ever
/// being asked.
#[tokio::test(flavor = "multi_thread")]
async fn a_dropped_approval_wait_releases_its_pending_entry() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;

    for round in 0..40 {
        let request = approval_request(&format!("request:leak-{round}"));
        let fanout = server.fanout();
        let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
        let notification = client
            .read_frame()
            .await
            .unwrap_or_else(|| panic!("no approval.request in round {round}"));
        assert_eq!(
            notification["method"], "approval.request",
            "round {round}: {notification}"
        );
        assert_eq!(
            server.pending_approval_count(),
            1,
            "round {round}: the request must be registered while it waits"
        );
        waiter.abort();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while server.pending_approval_count() != 0 {
            assert!(
                std::time::Instant::now() < deadline,
                "round {round}: a cancelled wait left its pending approval behind"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
    }
}

/// # D2 regression (disconnect): nobody can answer, so the entry is released
#[tokio::test(flavor = "multi_thread")]
async fn a_disconnect_releases_the_approval_it_was_asked() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;

    let fanout = server.fanout();
    let waiter = tokio::spawn(async move {
        fanout
            .request_approval(approval_request("request:gone"))
            .await
    });
    let notification = client.read_frame().await.expect("approval.request");
    assert_eq!(notification["method"], "approval.request");
    assert_eq!(server.pending_approval_count(), 1);

    // The only audience goes away without answering.
    drop(client);
    let reply = tokio::time::timeout(std::time::Duration::from_secs(10), waiter)
        .await
        .expect("the waiter must be released, not left until expiresAt")
        .expect("waiter joins");
    assert_eq!(reply.decision, ApprovalFanoutDecision::Cancelled);
    assert_eq!(
        server.pending_approval_count(),
        0,
        "a disconnected audience must not keep holding a pending approval"
    );
}

/// # D1.4 (1): a half frame ended by the clock and one ended by EOF are one condition
///
/// `ipc-v1.md` F8 says a line that never terminated closes as `framing_incomplete`,
/// whether the stream ended (EOF) or the line sat unterminated for
/// `partialFrameTimeoutMs`. The EOF path already used that name; the timeout path
/// invented `framing_timeout`, so a client branching on the contract string filed
/// half frames as "unknown".
#[tokio::test(flavor = "multi_thread")]
async fn an_idle_timeout_reports_the_same_framing_code_as_an_eof_half_frame() {
    let limits = pet_rpc::Limits {
        partial_frame_timeout_ms: 200,
        ..pet_rpc::Limits::default()
    };
    let (_backend, server, mut idle) = start(limits).await;
    idle.hello().await;
    // Half a frame, then silence: only `partialFrameTimeoutMs` can end this one.
    idle.send_raw(b"{\"jsonrpc\":\"2.0\",\"id\":7,\"method\":\"ping\"")
        .await;
    let timeout_frame = first_error_frame(&mut idle).await;
    assert_eq!(timeout_frame["error"]["code"], -32032, "{timeout_frame}");

    // The same half frame, ended by the stream instead of by the clock.
    let mut eof = connect(&server);
    eof.hello().await;
    eof.send_raw(b"{\"jsonrpc\":\"2.0\",\"id\":8,\"method\":\"ping\"")
        .await;
    eof.stream.shutdown().await.expect("half-close the stream");
    let eof_frame = first_error_frame(&mut eof).await;
    assert_eq!(eof_frame["error"]["code"], -32032, "{eof_frame}");

    assert_eq!(
        timeout_frame["error"]["data"]["framingCode"], "framing_incomplete",
        "F8 names this condition framing_incomplete: {timeout_frame}"
    );
    assert_eq!(
        timeout_frame["error"]["data"]["framingCode"], eof_frame["error"]["data"]["framingCode"],
        "one contract condition must not have two names: timeout={timeout_frame} eof={eof_frame}"
    );
}

/// F8's subject is the **unterminated line**, not the quiet peer.
///
/// `partialFrameTimeoutMs` is named for a partial frame and its deadline belongs to
/// bytes that arrived without a `\n`. A client that sends nothing has no partial
/// frame; applying the deadline to the wait for the next frame closed every client
/// that thought for 30 s — and with it whatever turn was running
/// (SERVE-INCIDENT-20261212). Silence must cost nothing.
#[tokio::test(flavor = "multi_thread")]
async fn silence_between_frames_keeps_the_connection_open() {
    let limits = pet_rpc::Limits {
        partial_frame_timeout_ms: 200,
        ..pet_rpc::Limits::default()
    };
    let (_backend, _server, mut client) = start(limits).await;
    client.hello().await;

    // Three times the deadline, then a frame: the answer must come back on this
    // connection. `call` panics if the peer closed or stopped answering.
    tokio::time::sleep(Duration::from_millis(600)).await;
    let pong = client.call("ping", json!({})).await;
    assert_eq!(
        pong["result"]["kind"], "ping",
        "the connection is still a connection: {pong}"
    );

    // And the deadline is still armed for a real half frame on the same connection.
    tokio::time::sleep(Duration::from_millis(600)).await;
    client
        .send_raw(b"{\"jsonrpc\":\"2.0\",\"id\":11,\"method\":\"ping\"")
        .await;
    let fault = first_error_frame(&mut client).await;
    assert_eq!(fault["error"]["code"], -32032, "{fault}");
    assert_eq!(
        fault["error"]["data"]["framingCode"], "framing_incomplete",
        "{fault}"
    );
}

/// # D1.4 (2): `maxSessions` is an instance cap with its own code
///
/// The counter only ever fed `diagnostics.query`; 33 sessions attached to one
/// connection and every one of them was admitted. §9.1: `maxSessions=16` (instance),
/// over the cap the answer is `-32023` and the connection stays open — never a
/// silent LRU eviction of somebody's live session.
#[tokio::test(flavor = "multi_thread")]
async fn the_session_beyond_the_instance_cap_is_refused_with_32023() {
    let limits = pet_rpc::Limits::test_small();
    assert_eq!(
        limits.max_sessions, 4,
        "the small fixture set is the cap here"
    );
    let (_backend, _server, mut client) = start(limits).await;
    client.hello().await;
    for index in 0..4 {
        let response = attach_session(&mut client, &format!("session:q{index}")).await;
        assert_eq!(
            response["result"]["kind"], "attach",
            "session {index} must be admitted: {response}"
        );
    }

    let refused = attach_session(&mut client, "session:q4").await;
    assert_eq!(
        refused["error"]["code"], -32023,
        "the fifth distinct session must be refused by name: {refused}"
    );
    assert_eq!(
        refused["error"]["errorName"], "session_quota_exceeded",
        "{refused}"
    );

    // §9.1 "保持": the connection survives the refusal.
    let pong = client.call("ping", json!({"nonce": "after-refusal"})).await;
    assert_eq!(pong["result"]["kind"], "ping", "{pong}");

    // Nobody was evicted to make room for anyone.
    let diagnostics = client.call("diagnostics.query", json!({})).await;
    assert_eq!(
        diagnostics["result"]["counters"]["sessions"], 4,
        "{diagnostics}"
    );

    // A session that already holds a slot is not refused by the cap.
    let again = attach_session(&mut client, "session:q0").await;
    assert_eq!(again["result"]["kind"], "attach", "{again}");

    // `session.submit` introduces a session too, so it answers with the same code.
    let submission = client
        .call(
            "session.submit",
            json!({
                "identity": identity_for("session:q5").to_value(),
                "submission": {"submissionId": "submission:q5", "payload": {"text": "hello"}},
            }),
        )
        .await;
    assert_eq!(
        submission["error"]["code"], -32023,
        "a submit that would introduce a seventeenth session must be refused: {submission}"
    );
}

/// # D1.4 (3): the approval beyond `maxPendingApprovals` says so on the wire
///
/// §9.1 gives this cap its own code (`-32026 approval_quota_exceeded`, turn
/// fail-closed) and B9 forbids folding it into "deny": the turn was never asked, so
/// the client cannot tell a policy refusal from a quota refusal. The code existed in
/// the table and was never constructed — the extra request was denied in silence.
#[tokio::test(flavor = "multi_thread")]
async fn the_approval_beyond_the_quota_is_refused_with_32026_and_no_silence() {
    let limits = pet_rpc::Limits {
        max_pending_approvals: 2,
        ..pet_rpc::Limits::default()
    };
    let (_backend, server, mut client) = start(limits).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;

    let mut asked = Vec::new();
    for index in 0..2 {
        let request = approval_request(&format!("request:quota-{index}"));
        let fanout = server.fanout();
        asked.push(tokio::spawn(async move {
            fanout.request_approval(request).await
        }));
        let notification = client.read_frame().await.expect("approval.request");
        assert_eq!(
            notification["method"], "approval.request",
            "round {index}: {notification}"
        );
    }
    assert_eq!(server.pending_approval_count(), 2);

    let fanout = server.fanout();
    let refused = fanout
        .request_approval(approval_request("request:quota-over"))
        .await;
    assert_ne!(
        refused.decision,
        ApprovalFanoutDecision::Allow,
        "a request nobody was asked cannot be allowed"
    );

    let frame = client
        .read_frame()
        .await
        .expect("the quota refusal must be a frame, not silence");
    assert_eq!(frame["error"]["code"], -32026, "{frame}");
    assert_eq!(
        frame["error"]["errorName"], "approval_quota_exceeded",
        "{frame}"
    );
    assert_eq!(
        frame["error"]["data"]["turnOutcome"], "fail_closed",
        "{frame}"
    );
    assert_eq!(
        server.pending_approval_count(),
        2,
        "the refused request must not be parked as a pending approval"
    );
    for waiter in asked {
        waiter.abort();
    }
}

async fn first_error_frame(client: &mut Client) -> Value {
    for _ in 0..16 {
        let Some(frame) = client.read_frame().await else {
            break;
        };
        if frame.get("error").is_some() {
            return frame;
        }
    }
    panic!("the connection ended without an error frame");
}

fn identity_for(session: &str) -> Identity {
    Identity::new(
        "profile:stub",
        "instance:stub",
        7,
        "backend:local-harness",
        session,
        "branch:b1",
    )
}

async fn attach_session(client: &mut Client, session: &str) -> Value {
    client
        .call(
            "session.attach",
            json!({
                "identity": identity_for(session).to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await
}

async fn attach_for_approvals(client: &mut Client) {
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(response["result"]["kind"], "attach", "{response}");
}

fn approval_request(request_id: &str) -> ApprovalFanoutRequest {
    ApprovalFanoutRequest {
        delegation: None,
        identity: identity(),
        request_id: request_id.to_string(),
        operation_id: "operation:op1".to_string(),
        approval_revision: 1,
        expires_at: pet_kernel::time::format_rfc3339_millis(
            pet_kernel::time::now_epoch_millis() + 10_000,
        ),
        target_digest: sha256_digest(b"args"),
        summary: "fs.write on C:/work/a.txt".to_string(),
        tool_name: "fs.write".to_string(),
        normalized_target: "C:/work/a.txt".to_string(),
    }
}

// ---------------------------------------------------------------------------
// The real named pipe: a flood on one key, other keys, and the connection quota
// ---------------------------------------------------------------------------

/// Windows named-pipe flood, driven through the production transport.
///
/// `a_growing_display_stream_never_exceeds_the_lane_budget` proves the lane bound
/// over an in-memory pair; this proves the same bound holds when the other end is a
/// real `CreateNamedPipeW` instance whose client stops reading, and that the two
/// *other* declared bounds behave at the same time:
///
/// * a second key on the same endpoint keeps answering while the first key's lane is
///   being flooded (no shared queue, no cross-talk);
/// * the connection quota refuses the client past `maxConnections` with the
///   contract's quota error instead of a silent close.
///
/// Upstream reference for the "private, exclusive, one instance per client" shape:
/// dim `crates/dim-app-server/tests/named_pipe_flow.rs:162`
/// (`named_pipe_is_private_exclusive_and_shares_session_cleanup`). Only the pattern
/// is reused — the quotas and lane semantics are ours (`contracts/ipc-v1.md` §9).
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_named_pipe_flood_stays_bounded_and_the_extra_connection_is_refused() {
    use tokio::net::windows::named_pipe::{ClientOptions, NamedPipeClient};

    const CAP: usize = 8 * 1024;

    async fn open(name: &str) -> Client<NamedPipeClient> {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
        loop {
            match ClientOptions::new().open(name) {
                Ok(pipe) => return Client::new(pipe),
                Err(error) => {
                    assert!(
                        tokio::time::Instant::now() < deadline,
                        "the named pipe never accepted a client: {error}"
                    );
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            }
        }
    }

    let mut limits = pet_rpc::Limits::test_small();
    limits.droppable_bytes = CAP as u64;
    limits.max_display_snapshot_bytes = CAP as u64;
    limits.max_connections = 3;
    let backend = StubBackend::new(limits.clone());
    let server = Server::new(backend.clone());
    let name = format!(
        "\\\\.\\pipe\\pet-d3-flood-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let pipe_name = name.clone();
    let pipe_server = Arc::clone(&server);
    // `run_named_pipe` is not `Send` (the pipe DACL holds a raw Win32 handle), so the
    // production transport runs on its own current-thread runtime instead of
    // `tokio::spawn`. It is still the real `CreateNamedPipeW` instance the product uses.
    let pipe_task = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("pipe runtime");
        runtime.block_on(pet_rpc::run_named_pipe(pipe_server, pipe_name))
    });

    // Two keys on one endpoint: one goes quiet mid-stream, the other must keep working.
    let mut silent = open(&name).await;
    silent.hello().await;
    let attached = silent
        .call(
            "session.attach",
            json!({
                "identity": identity_for("session:s1").to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(attached["result"]["kind"], "attach");

    let mut other = open(&name).await;
    other.hello().await;
    let attached = other
        .call(
            "session.attach",
            json!({
                "identity": identity_for("session:s2").to_value(),
                "cursor": {"mode": "live_only", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(attached["result"]["kind"], "attach");

    // Flood key `s1` faster than a client that is not reading can drain it.
    let mut full = String::new();
    for revision in 1..=160u64 {
        let delta = "x".repeat(120);
        full.push_str(&delta);
        server.fanout().display(pet_rpc::DisplayFanout {
            identity: identity_for("session:s1"),
            stream: pet_rpc::DisplayStream::AssistantText,
            purpose: pet_rpc::DisplayPurpose::Answer,
            revision,
            replace: false,
            delta,
            full_text: full.clone(),
            complete: false,
        });
    }

    // The other key is unaffected: it never sees `s1`'s frames and still answers.
    let quiet_until = tokio::time::Instant::now() + Duration::from_millis(300);
    let mut foreign = Vec::new();
    while tokio::time::Instant::now() < quiet_until {
        match tokio::time::timeout_at(quiet_until, other.read_frame()).await {
            Ok(Some(frame)) => foreign.push(frame),
            Ok(None) => panic!("the second key's connection must stay open"),
            Err(_) => break,
        }
    }
    let leaked: Vec<Value> = foreign
        .into_iter()
        .filter(|frame| frame["params"]["identity"]["sessionId"] == json!("session:s1"))
        .collect();
    assert!(
        leaked.is_empty(),
        "another key's lane must not receive this key's display frames: {leaked:?}"
    );
    let ping = other.call("ping", json!({})).await;
    assert_eq!(ping["result"]["kind"], "ping");

    // The flooded key drains: bounded frames, coalescing instead of unbounded growth.
    let frames = drain_display_until_ping(&mut silent).await;
    assert!(
        !frames.is_empty(),
        "the flood must still leave a usable snapshot behind"
    );
    let mut coalesced = 0usize;
    for frame in &frames {
        let text = display_text(frame);
        assert!(
            text.len() <= CAP,
            "a display frame carried {} bytes, budget {CAP}: the lane bound leaked",
            text.len()
        );
        if frame["params"]["droppedSinceLast"].as_u64().unwrap_or(0) > 0
            || frame["params"]["mode"] == json!("snapshot")
        {
            coalesced += 1;
        }
    }
    assert!(
        coalesced >= 1,
        "the lane must coalesce (snapshot or droppedSinceLast) rather than queue every revision"
    );

    // The quota: the client past `maxConnections` is told why, not silently dropped.
    // Instance #3 is still inside the quota; the next one is not.
    let mut third = open(&name).await;
    let hello = third.hello().await;
    assert_eq!(hello["result"]["kind"], "hello");

    let mut refused = open(&name).await;
    let frame = tokio::time::timeout(Duration::from_secs(20), refused.read_frame())
        .await
        .expect("the refused connection must be answered, not left hanging")
        .expect("the refusal is a frame, not a silent close");
    assert_eq!(
        frame["error"]["data"]["maxConnections"],
        json!(limits.max_connections),
        "the refusal must name the quota it hit: {frame:?}"
    );

    drop((silent, other, third, refused));
    let _ = pipe_task; // the pipe thread ends with the test process
}

/// The same endpoint, `maxConnections` clients at once: every one of them is served and
/// the quota is what refuses the next — the bound is a count of live connections, not a
/// per-frame counter that never trips.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn every_connection_inside_the_quota_is_served_and_the_next_is_refused() {
    use tokio::net::windows::named_pipe::{ClientOptions, NamedPipeClient};

    async fn open(name: &str) -> Client<NamedPipeClient> {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
        loop {
            match ClientOptions::new().open(name) {
                Ok(pipe) => return Client::new(pipe),
                Err(_) => {
                    assert!(tokio::time::Instant::now() < deadline, "pipe never opened");
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            }
        }
    }

    let mut limits = pet_rpc::Limits::test_small();
    limits.max_connections = 3;
    let backend = StubBackend::new(limits.clone());
    let server = Server::new(backend.clone());
    let name = format!(
        "\\\\.\\pipe\\pet-d3-quota-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let pipe_name = name.clone();
    let pipe_server = Arc::clone(&server);
    // `run_named_pipe` is not `Send` (the pipe DACL holds a raw Win32 handle), so the
    // production transport runs on its own current-thread runtime instead of
    // `tokio::spawn`. It is still the real `CreateNamedPipeW` instance the product uses.
    let pipe_task = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("pipe runtime");
        runtime.block_on(pet_rpc::run_named_pipe(pipe_server, pipe_name))
    });

    let mut clients = Vec::new();
    for _ in 0..limits.max_connections {
        let mut client = open(&name).await;
        let hello = client.hello().await;
        assert_eq!(hello["result"]["kind"], "hello");
        clients.push(client);
    }

    let mut refused = open(&name).await;
    let frame = tokio::time::timeout(Duration::from_secs(20), refused.read_frame())
        .await
        .expect("the refused connection is answered")
        .expect("refusal frame");
    assert!(
        frame.get("error").is_some(),
        "expected a quota error: {frame:?}"
    );
    assert_eq!(server.limits().max_connections, limits.max_connections);

    drop((clients, refused));
    let _ = pipe_task;
}

// ---------------------------------------------------------------------------
// usage.query: the read-only per-request ledger surface
// ---------------------------------------------------------------------------

/// One usage row, shaped exactly like the events contract's `usageBlock` (which the
/// harness test beside this file validates against the shipped schema).
fn usage_row(request_id: &str, source: &str, input: u64, cached: Option<u64>) -> Value {
    json!({
        "requestId": request_id,
        "attempt": 1,
        "usageSource": source,
        "accountingBasis": "full_input",
        "epochId": "cache-epoch:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "requestKind": "planner",
        "inputTokens": input,
        "cachedInputTokens": cached,
        "cacheWriteTokens": null,
        "outputTokens": 64,
        "reasoningTokens": null,
        "providerRaw": null,
        "totalTokens": input + 64,
        "missing": if source == "provider_missing" {
            json!({"reason": "provider_did_not_report"})
        } else {
            Value::Null
        },
        "cache": {
            "previousEpochId": null,
            "prefixEpochUnchanged": false,
            "previousCachedInputTokens": null,
            "cachedDelta": null,
            "hitRate": if cached.is_some() { json!(0.5) } else { Value::Null },
        },
        "estimated": if source == "provider_missing" {
            json!({"estimatorVersion": pet_loop::USAGE_ESTIMATOR_VERSION, "inputTokens": 900, "outputTokens": 64})
        } else {
            Value::Null
        },
    })
}

/// The surface answers with the rows the turn recorded, for the turn that was asked
/// about, and says so in its own result — nothing else in this test would catch a
/// method that answered with a *different* turn's ledger.
#[tokio::test(flavor = "multi_thread")]
async fn usage_query_returns_the_asked_turns_own_rows() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_usage(
        "turn:u1",
        vec![
            usage_row("request:u1-1", "provider_reported", 1_000, Some(500)),
            usage_row("request:u1-2", "provider_missing", 0, None),
        ],
        false,
        vec!["request:u1-2"],
    );
    backend.set_usage(
        "turn:u2",
        vec![usage_row(
            "request:u2-1",
            "provider_reported",
            2_000,
            Some(1_800),
        )],
        true,
        vec![],
    );

    let response = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:u1"}),
        )
        .await;
    assert_eq!(response["result"]["kind"], "usage", "{response}");
    assert_eq!(response["result"]["turnId"], "turn:u1");
    let rows = response["result"]["requests"].as_array().expect("rows");
    assert_eq!(rows.len(), 2, "{response}");
    assert_eq!(rows[0]["requestId"], "request:u1-1");
    assert_eq!(
        rows[0]["cachedInputTokens"], 500,
        "the cache part of the row is what the panel asked for: {response}"
    );
    assert_eq!(
        rows[1]["usageSource"], "provider_missing",
        "an unmeasured request is explicit, never a zero that looks measured: {response}"
    );
    assert_eq!(
        rows[1]["estimated"]["estimatorVersion"],
        pet_loop::USAGE_ESTIMATOR_VERSION
    );
    assert_eq!(response["result"]["usageComplete"], false);
    assert_eq!(
        response["result"]["missingRequestIds"],
        json!(["request:u1-2"])
    );
    assert_eq!(response["result"]["truncated"], false);

    // The other turn answers with its own rows only: this is the anti-mixing check.
    let second = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:u2"}),
        )
        .await;
    assert_eq!(second["result"]["turnId"], "turn:u2");
    assert_eq!(second["result"]["requests"][0]["requestId"], "request:u2-1");
    assert_eq!(second["result"]["usageComplete"], true);
    assert_eq!(second["result"]["requests"].as_array().unwrap().len(), 1);
}

/// A turn with no ledger is refused, and the refusal says *why*: "still running" and
/// "aged out" call for opposite client actions, so an empty row list would be a lie
/// either way. The running case points at the turn that really is running.
#[tokio::test(flavor = "multi_thread")]
async fn a_turn_without_a_ledger_is_refused_with_the_reason() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_running(Some("turn:live"));

    let response = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:live"}),
        )
        .await;
    assert_eq!(response["error"]["code"], -32602, "{response}");
    assert_eq!(
        response["error"]["data"]["runningTurnId"], "turn:live",
        "the refusal names the turn that is actually running: {response}"
    );
    assert!(
        response.get("result").is_none(),
        "a missing ledger must not be answered with an empty list: {response}"
    );
}

/// The reader's own ceiling is honoured and stated. A silently short list would be
/// indistinguishable from "this turn only made one request".
#[tokio::test(flavor = "multi_thread")]
async fn the_reader_ceiling_is_honoured_and_reported() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.set_usage(
        "turn:many",
        (1..=3)
            .map(|index| {
                usage_row(
                    &format!("request:many-{index}"),
                    "provider_reported",
                    100 * index,
                    Some(50),
                )
            })
            .collect(),
        true,
        vec![],
    );

    let response = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:many", "limitRows": 2}),
        )
        .await;
    assert_eq!(response["result"]["requests"].as_array().unwrap().len(), 2);
    assert_eq!(
        response["result"]["truncated"], true,
        "a short answer says it is short: {response}"
    );
}

/// The reader ceiling was widened from 64 to 4096 so a long turn can be read whole, while the
/// default still bounds old clients to 64 and a ledger past 4096 is cut at the contract ceiling
/// rather than answered without bound.
#[tokio::test(flavor = "multi_thread")]
async fn the_usage_ceiling_reads_a_long_ledger_and_caps_at_4096() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let long_rows: Vec<Value> = (1..=4097)
        .map(|index| {
            usage_row(
                &format!("request:long-{index}"),
                "provider_reported",
                index,
                Some(1),
            )
        })
        .collect();
    backend.set_usage("turn:long", long_rows, true, vec![]);

    // No limitRows: the compatible default is still 64 and says it truncated.
    let defaulted = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:long"}),
        )
        .await;
    assert_eq!(
        defaulted["result"]["requests"].as_array().unwrap().len(),
        64,
        "{defaulted}"
    );
    assert_eq!(defaulted["result"]["truncated"], true, "{defaulted}");

    // A caller can ask past the old 64 ceiling and receives that many rows in order.
    let widened = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:long", "limitRows": 100}),
        )
        .await;
    let rows = widened["result"]["requests"].as_array().unwrap();
    assert_eq!(rows.len(), 100, "{widened}");
    assert_eq!(rows[0]["requestId"], "request:long-1");
    assert_eq!(rows[99]["requestId"], "request:long-100");
    assert_eq!(widened["result"]["truncated"], true, "{widened}");

    // 4097 rows against a 4096 ceiling stops at 4096 and marks the cut.
    let capped = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:long", "limitRows": 4096}),
        )
        .await;
    let rows = capped["result"]["requests"].as_array().unwrap();
    assert_eq!(rows.len(), 4096, "{}", rows.len());
    assert_eq!(rows[4095]["requestId"], "request:long-4096");
    assert_eq!(capped["result"]["truncated"], true);

    // A request beyond the ceiling is clamped, not rejected and not unbounded.
    let clamped = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:long", "limitRows": 5000}),
        )
        .await;
    assert_eq!(
        clamped["result"]["requests"].as_array().unwrap().len(),
        4096,
        "{clamped}"
    );
    assert_eq!(clamped["result"]["truncated"], true);

    // Exactly 4096 rows fit whole: the ceiling is a bound, not a truncation of its own.
    backend.set_usage(
        "turn:exact",
        (1..=4096)
            .map(|index| {
                usage_row(
                    &format!("request:exact-{index}"),
                    "provider_reported",
                    index,
                    Some(1),
                )
            })
            .collect(),
        true,
        vec![],
    );
    let whole = client
        .call(
            "usage.query",
            json!({"identity": identity().to_value(), "turnId": "turn:exact", "limitRows": 4096}),
        )
        .await;
    assert_eq!(whole["result"]["requests"].as_array().unwrap().len(), 4096);
    assert_eq!(
        whole["result"]["truncated"], false,
        "4096 rows are the whole ledger: {whole}"
    );
}

// ---------------------------------------------------------------------------
// G2-1: the config.* replies carry the shape the contract declares
// ---------------------------------------------------------------------------

/// A configuration surface that answers the **captured** replies.
///
/// The fixtures in `contracts/fixtures/config/` were recorded from a real
/// `pet-harness serve` (`evidence/45/w14-config-wire/capture_config_wire.py`), so
/// feeding them through the port is what lets one test compare three things that
/// otherwise drift apart silently: the contract, the bytes the binary really sends, and
/// the envelope the RPC layer puts around them.
struct FixtureConfigPort {
    fixtures: BTreeMap<&'static str, Value>,
}

impl FixtureConfigPort {
    fn load() -> FixtureConfigPort {
        let dir = contracts_dir().join("fixtures").join("config");
        let mut fixtures = BTreeMap::new();
        for (key, file) in [
            ("schemaReply", "schema-reply.json"),
            ("getPresent", "get-reply.json"),
            ("validateReply", "validate-reply.json"),
            ("patchCommitted", "patch-commit.json"),
            ("patchConflict", "patch-conflict.json"),
            ("runtimeDescribe", "describe-reply.json"),
        ] {
            let text = std::fs::read_to_string(dir.join(file))
                .unwrap_or_else(|error| panic!("read fixtures/config/{file}: {error}"));
            fixtures.insert(
                key,
                serde_json::from_str(&text)
                    .unwrap_or_else(|error| panic!("parse fixtures/config/{file}: {error}")),
            );
        }
        FixtureConfigPort { fixtures }
    }

    fn fixture(&self, key: &str) -> Value {
        self.fixtures
            .get(key)
            .cloned()
            .unwrap_or_else(|| panic!("no fixture {key}"))
    }
}

impl pet_rpc::ConfigPort for FixtureConfigPort {
    fn schema(&self) -> Result<Value, RpcFault> {
        Ok(self.fixture("schemaReply"))
    }

    fn get(&self, namespace: &str) -> Result<Option<Value>, RpcFault> {
        // `harness.connections` is the "never saved" namespace: the absent reply is
        // produced by the RPC layer, not by a port, so the branch it lands in is the one
        // the contract has to describe without a captured fixture.
        if namespace == "harness.connections" {
            return Ok(None);
        }
        Ok(Some(self.fixture("getPresent")))
    }

    fn validate(&self, _namespace: &str, _document: &Value) -> Result<Value, RpcFault> {
        Ok(self.fixture("validateReply"))
    }

    fn patch(&self, params: &Value) -> Result<Value, RpcFault> {
        // The port does not decide conflicts; the store does. Keying the fixture on the
        // mutation id is how this stub reaches both result shapes without pretending to
        // be a store.
        let conflict = params
            .get("mutationId")
            .and_then(Value::as_str)
            .map(|id| id.ends_with("conflict"))
            .unwrap_or(false);
        Ok(if conflict {
            self.fixture("patchConflict")
        } else {
            self.fixture("patchCommitted")
        })
    }

    fn describe(&self, _session_id: Option<&str>) -> Result<Value, RpcFault> {
        Ok(self.fixture("runtimeDescribe"))
    }
}

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn config_schema() -> Value {
    let text = std::fs::read_to_string(contracts_dir().join("config.schema.json"))
        .expect("read config.schema.json");
    serde_json::from_str(&text).expect("config.schema.json parses")
}

fn branch<'a>(schema: &'a Value, name: &str) -> &'a Value {
    &schema["$defs"][name]
}

/// One branch's declared key set and required list.
fn declared(branch: &Value) -> (Vec<String>, Vec<String>) {
    let properties: Vec<String> = branch["properties"]
        .as_object()
        .unwrap_or_else(|| panic!("branch has no properties: {branch}"))
        .keys()
        .cloned()
        .collect();
    let required: Vec<String> = branch["required"]
        .as_array()
        .expect("branch has no required list")
        .iter()
        .map(|value| value.as_str().unwrap_or_default().to_string())
        .collect();
    (properties, required)
}

/// The reply says what the branch says, and says nothing it does not say.
///
/// `closed` is the branch's own promise: the five `config.*` replies declare
/// `additionalProperties: false` (a client may rely on the full key set), while
/// `runtime.describe` is deliberately open (the snapshot is the growing half of the
/// system, so new facts may arrive).
fn assert_branch_shape(label: &str, branch: &Value, reply: &Value, closed: bool) {
    let (properties, required) = declared(branch);
    for name in &required {
        assert!(
            reply.get(name).is_some(),
            "{label}: the contract requires `{name}` and the reply does not carry it: {reply}"
        );
    }
    let fields = reply
        .as_object()
        .unwrap_or_else(|| panic!("{label}: a reply is an object"));
    for (key, value) in fields {
        if let Some(constant) = branch["properties"][key].get("const") {
            assert_eq!(
                value, constant,
                "{label}: `{key}` is declared as the constant {constant} and the reply says {value}"
            );
        }
        assert!(
            !closed || properties.contains(&key.to_string()),
            "{label}: the reply carries `{key}`, which this closed branch does not declare \
             (declared: {properties:?})"
        );
    }
}

/// The five configuration methods answer the shapes `contracts/config.schema.json`
/// declares — envelope included, not just the method names.
///
/// Before this test the only assertion about the catalog was that its **names** match
/// the contract. Nothing noticed a reply field being renamed, so a panel could read
/// `reply["revision"]`, get `null`, and show "已保存" over a save nobody could verify.
#[tokio::test(flavor = "multi_thread")]
async fn the_config_replies_have_the_shape_the_contract_declares() {
    let schema = config_schema();
    let backend = StubBackend::new(pet_rpc::Limits::default());
    backend.serve_config(Arc::new(FixtureConfigPort::load()));
    let server = Server::new(backend.clone());
    let mut client = connect(&server);
    client.hello().await;

    let fixture = FixtureConfigPort::load();

    let reply = client.call("config.schema", json!({})).await;
    let schema_reply = reply["result"].clone();
    assert_eq!(schema_reply["kind"], "config.schema");
    assert_branch_shape(
        "config.schema",
        branch(&schema, "schemaReply"),
        &schema_reply,
        true,
    );
    assert_eq!(
        schema_reply,
        fixture.fixture("schemaReply"),
        "the RPC layer must hand the port's catalogue through unchanged"
    );

    let reply = client
        .call("config.get", json!({"namespace": "harness.execution"}))
        .await;
    let present = reply["result"].clone();
    assert_eq!(present["present"], true);
    assert_branch_shape(
        "config.get (present)",
        branch(&schema, "getPresent"),
        &present,
        true,
    );

    let reply = client
        .call("config.get", json!({"namespace": "harness.connections"}))
        .await;
    let absent = reply["result"].clone();
    assert_eq!(absent["present"], false);
    assert_eq!(absent["document"], Value::Null);
    assert_branch_shape(
        "config.get (absent)",
        branch(&schema, "getAbsent"),
        &absent,
        true,
    );

    let reply = client
        .call(
            "config.validate",
            json!({"namespace": "harness.execution", "document": {}}),
        )
        .await;
    let validated = reply["result"].clone();
    assert_branch_shape(
        "config.validate",
        branch(&schema, "validateReply"),
        &validated,
        true,
    );
    // The contract states this equality as a refinement; the reply must satisfy it.
    assert_eq!(
        validated["valid"],
        json!(validated["errors"]
            .as_array()
            .map(Vec::is_empty)
            .unwrap_or(false)),
        "valid is exactly \"errors is empty\": {validated}"
    );

    let reply = client
        .call(
            "config.patch",
            json!({
                "namespace": "harness.execution",
                "expectedRevision": 3,
                "patch": {"approvalMode": "ask"},
                "mutationId": "mutation:shape-1",
            }),
        )
        .await;
    let committed = reply["result"].clone();
    assert_eq!(committed["kind"], "config.patch");
    assert_branch_shape(
        "config.patch (committed)",
        branch(&schema, "patchCommitted"),
        &committed,
        true,
    );

    let reply = client
        .call(
            "config.patch",
            json!({
                "namespace": "harness.execution",
                "expectedRevision": 2,
                "patch": {"approvalMode": "allow"},
                "mutationId": "mutation:shape-conflict",
            }),
        )
        .await;
    assert!(
        reply.get("error").is_none(),
        "a lost compare-and-swap is an answer, not a protocol error: {reply}"
    );
    let conflict = reply["result"].clone();
    assert_eq!(conflict["kind"], "config.patch.conflict");
    assert_branch_shape(
        "config.patch (conflict)",
        branch(&schema, "patchConflict"),
        &conflict,
        true,
    );

    let reply = client.call("runtime.describe", json!({})).await;
    let described = reply["result"].clone();
    assert_eq!(described["kind"], "runtime.describe");
    assert_branch_shape(
        "runtime.describe",
        branch(&schema, "runtimeDescribe"),
        &described,
        false,
    );
}

/// A backend that does not own configuration says so, in the one way a client can act
/// on: `-32601` **plus** where the method is implemented.
///
/// The methods are in the catalog for every backend (that is what the catalog is), so
/// "method_not_found" alone would read as "this protocol has no settings". The
/// `implementedIn` payload is what lets a client tell a protocol-era gap from a
/// backend-role gap.
#[tokio::test(flavor = "multi_thread")]
async fn a_backend_without_configuration_answers_32601_and_names_the_implementer() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    for (method, params) in [
        ("config.schema", json!({})),
        ("config.get", json!({"namespace": "harness.execution"})),
        (
            "config.validate",
            json!({"namespace": "harness.execution", "document": {}}),
        ),
        (
            "config.patch",
            json!({
                "namespace": "harness.execution",
                "expectedRevision": null,
                "patch": {},
                "mutationId": "mutation:no-port",
            }),
        ),
        ("runtime.describe", json!({})),
    ] {
        let reply = client.call(method, params).await;
        let error = reply
            .get("error")
            .unwrap_or_else(|| panic!("{method} must refuse on this backend: {reply}"));
        assert_eq!(error["code"], -32601, "{method}: {reply}");
        assert_eq!(
            error["data"]["implementedIn"], "pet-harness",
            "{method}: the refusal must name who does implement it: {reply}"
        );
    }
}

/// The method catalog and the generated schema must name the same methods. Without
/// this, a method can be dispatchable but absent from the contract (or the reverse)
/// and nothing fails.
#[test]
fn the_method_catalog_matches_the_contract() {
    let contracts = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts");
    let text =
        std::fs::read_to_string(contracts.join("ipc.schema.json")).expect("read ipc.schema.json");
    let schema: Value = serde_json::from_str(&text).expect("ipc.schema.json parses");
    let declared: Vec<String> = schema["$defs"]["methodName"]["enum"]
        .as_array()
        .expect("methodName enum")
        .iter()
        .map(|value| value.as_str().unwrap_or_default().to_string())
        .collect();
    let mut implemented: Vec<String> = pet_rpc::METHODS.iter().map(|m| m.to_string()).collect();
    let mut declared = declared;
    implemented.sort();
    declared.sort();
    assert_eq!(
        implemented, declared,
        "the dispatchable method list and the contract's enum must be the same set"
    );
    assert!(
        implemented.contains(&"usage.query".to_string()),
        "the usage surface is part of the catalog"
    );
}

// ---------------------------------------------------------------------------
// D4.5-A2: an approval answer names a scope, and a stop names a turn
// ---------------------------------------------------------------------------

/// `approval.respond` must answer **the approval it names**, not just any pending
/// request whose id it quotes.
///
/// The pending entry carries the full identity of the operation that is waiting
/// (session, branch, turn, operation). The RPC layer used to parse the caller's
/// identity and then drop it (`let _ = identity;`), so a stale view of an older turn
/// could approve a newer operation as long as the `requestId` was still pending
/// (default window: 120 s).
#[tokio::test(flavor = "multi_thread")]
async fn an_approval_answer_from_another_turn_is_refused_and_keeps_the_entry_pending() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;

    let request = approval_request("request:perm-scope");
    let expected_turn = request
        .identity
        .turn_id
        .clone()
        .expect("the fixture names a turn");
    let fanout = server.fanout();
    let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
    let notification = client.read_frame().await.expect("approval.request");
    assert_eq!(notification["method"], "approval.request");

    // Same session/branch, **another turn**: this is the stale card.
    let stale = Identity::new(
        "profile:stub",
        "instance:stub",
        7,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:older");
    let refused = client
        .call(
            "approval.respond",
            json!({
                "identity": stale.to_value(),
                "requestId": "request:perm-scope",
                "decision": "allow",
                "approvalRevision": 1,
                "targetDigest": sha256_digest(b"args"),
            }),
        )
        .await;
    assert_eq!(
        refused["error"]["code"], -32042,
        "an answer from another turn must be refused: {refused}"
    );
    assert!(
        !waiter.is_finished(),
        "a refused answer must not resolve the waiter"
    );

    // The refusal must not consume the entry: the turn's own answer still works.
    let accepted = client
        .call(
            "approval.respond",
            json!({
                "identity": identity()
                    .with_turn(&expected_turn)
                    .with_operation("operation:op1")
                    .with_request("request:perm-scope")
                    .to_value(),
                "requestId": "request:perm-scope",
                "decision": "allow",
                "approvalRevision": 1,
                "targetDigest": sha256_digest(b"args"),
            }),
        )
        .await;
    assert_eq!(
        accepted["result"]["resolved"], true,
        "the owning turn can still answer: {accepted}"
    );
    let reply = waiter.await.expect("waiter joins");
    assert_eq!(reply.decision, ApprovalFanoutDecision::Allow);
}

/// A stop that names a turn must be checked **where the turn is taken**, not before it.
///
/// The RPC layer used to read `running_turn`, release the lock, and call
/// `backend.cancel`, which takes its own lock. A turn inserted between those two locks
/// received a stop meant for its predecessor. The backend now gets the `expectedTurnId`
/// and validates it inside the same critical section, so this interleaving is refused.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_naming_an_older_turn_does_not_reach_the_turn_that_took_its_place() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;

    // `running_turn` says "nothing yet" while the backend's own lock already holds a
    // newer turn — exactly the window between the two former lock acquisitions.
    *backend.cancel_sees_running.lock().expect("sees") = Some("turn:newer".to_string());
    let refused = client
        .call(
            "turn.cancel",
            json!({
                "identity": identity().with_turn("turn:older").to_value(),
                "reason": "user_stop",
            }),
        )
        .await;
    assert_eq!(
        refused["error"]["code"], -32042,
        "the stop must not be delivered to the newer turn: {refused}"
    );
    assert_eq!(
        backend.cancels.load(Ordering::SeqCst),
        0,
        "the backend must refuse before recording a cancellation"
    );
    assert_eq!(
        backend
            .cancel_expectations
            .lock()
            .expect("expectations")
            .clone(),
        vec![Some("turn:older".to_string())],
        "the RPC layer must hand the named turn to the backend"
    );

    // The turn that really wants to stop is accepted.
    *backend.cancel_sees_running.lock().expect("sees") = Some("turn:older".to_string());
    let accepted = client
        .call(
            "turn.cancel",
            json!({
                "identity": identity().with_turn("turn:older").to_value(),
                "reason": "user_stop",
            }),
        )
        .await;
    assert_eq!(accepted["result"]["kind"], "cancel", "{accepted}");
    assert_eq!(backend.cancels.load(Ordering::SeqCst), 1);
}

/// Every dimension of the pending approval's identity is required, not just the ones the
/// caller happened to name (D4.5-A2, contract-assessed shape: session + branch + turn +
/// operation + request).
#[tokio::test(flavor = "multi_thread")]
async fn an_approval_answer_missing_any_identity_dimension_is_refused() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;

    let request = approval_request("request:perm-complete");
    let turn = request.identity.turn_id.clone().expect("turn");
    let operation = request.operation_id.clone();
    let fanout = server.fanout();
    let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
    let _ = client.read_frame().await.expect("approval.request");

    // The bare identity has no turn/operation/request: every case below adds all but the
    // dimension it is testing (dropping one from a fully populated identity would leave
    // the fixture's own `turn:t1` in place and test nothing).
    let base = Identity::new(
        "profile:stub",
        "instance:stub",
        7,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    );
    let complete = base
        .clone()
        .with_turn(&turn)
        .with_operation(&operation)
        .with_request("request:perm-complete");

    // Each case drops exactly one dimension (or names a different one).
    let cases: Vec<(&str, Identity)> = vec![
        (
            "no turnId",
            base.clone()
                .with_operation(&operation)
                .with_request("request:perm-complete"),
        ),
        (
            "no operationId",
            base.clone()
                .with_turn(&turn)
                .with_request("request:perm-complete"),
        ),
        (
            "requestId is another request",
            complete.clone().with_request("request:somebody-else"),
        ),
        ("another turn", complete.clone().with_turn("turn:older")),
    ];
    for (label, candidate) in cases {
        let refused = client
            .call(
                "approval.respond",
                json!({
                    "identity": candidate.to_value(),
                    "requestId": "request:perm-complete",
                    "decision": "allow",
                    "approvalRevision": 1,
                    "targetDigest": sha256_digest(b"args"),
                }),
            )
            .await;
        assert_eq!(
            refused["error"]["code"], -32042,
            "{label}: an incomplete identity must be refused, got {refused}"
        );
        assert!(
            !waiter.is_finished(),
            "{label}: a refused answer must not resolve the waiter"
        );
    }

    // The complete identity still answers, which proves the refusals above did not
    // consume the pending entry.
    let accepted = client
        .call(
            "approval.respond",
            json!({
                "identity": complete.to_value(),
                "requestId": "request:perm-complete",
                "decision": "allow",
                "approvalRevision": 1,
                "targetDigest": sha256_digest(b"args"),
            }),
        )
        .await;
    assert_eq!(accepted["result"]["resolved"], true, "{accepted}");
    let reply = waiter.await.expect("waiter joins");
    assert_eq!(reply.decision, ApprovalFanoutDecision::Allow);
}

// ---------------------------------------------------------------------------
// The advertised limit family, audited from the wire (D4.5-A7)
// ---------------------------------------------------------------------------

/// What `hello` may advertise, and nothing else.
///
/// Eleven keys were withdrawn in D4.5-A7 because nothing read them (nine named by the
/// recon, plus `maxConnectionSharePercent` and `maxInflightRequests`). `xtask check`
/// scans the sources and the contract; this list is the wire side of the same audit, so a
/// key cannot come back without someone deliberately editing it here.
const ADVERTISED_LIMITS: &[&str] = &[
    "maxFrameBytes",
    "maxParseDepth",
    "maxConnections",
    "maxSessions",
    "maxSubscriptionsPerSession",
    "maxPendingApprovals",
    "reliableQueueFrames",
    "droppableBytes",
    "attachReplayEvents",
    "attachReplayBytes",
    "maxDisplaySnapshotBytes",
    "retentionEvents",
    "retentionSeconds",
    "partialFrameTimeoutMs",
    "helloTimeoutMs",
];

const WITHDRAWN_LIMITS: &[&str] = &[
    "reliableQueueBytes",
    "controlReserveBytes",
    "globalOutboundBytes",
    "globalOutboundFrames",
    "globalMemoryBytes",
    "maxConnectionSharePercent",
    "sessionWindowBytes",
    "diagnosticFramesPerSecond",
    "diagnosticBytesPerSecond",
    "maxUnconsumedInputs",
    "maxInflightRequests",
];

#[tokio::test(flavor = "multi_thread")]
async fn the_hello_payload_advertises_exactly_the_audited_keys() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    let hello = client.hello().await;
    let limits = hello["result"]["limits"]
        .as_object()
        .expect("hello carries the limits object");

    let mut advertised: Vec<&str> = limits.keys().map(String::as_str).collect();
    advertised.sort_unstable();
    let mut expected: Vec<&str> = ADVERTISED_LIMITS.to_vec();
    expected.sort_unstable();
    assert_eq!(
        advertised, expected,
        "the advertised object is the audited set: a new key needs a reader and a row in \
         ipc-v1.md §9.1, and this list is where that decision is written down"
    );
    for key in WITHDRAWN_LIMITS {
        assert!(
            !limits.contains_key(*key),
            "{key} was withdrawn because nothing read it; advertising it again would \
             promise a budget this build cannot enforce"
        );
    }
    assert_eq!(
        ADVERTISED_LIMITS.len() + WITHDRAWN_LIMITS.len(),
        26,
        "the audit accounted for every key the old contract advertised"
    );
}

/// A retained key with no refusal test is only half-audited. `maxSubscriptionsPerSession`
/// had a producer and no test until this one.
#[tokio::test(flavor = "multi_thread")]
async fn the_subscription_beyond_the_cap_is_refused_with_32025() {
    let limits = pet_rpc::Limits::test_small();
    assert_eq!(
        limits.max_subscriptions_per_session, 2,
        "the small fixture set is the cap here"
    );
    let (_backend, server, mut first) = start(limits).await;
    first.hello().await;
    assert_eq!(
        attach_session(&mut first, "session:views").await["result"]["kind"],
        "attach",
        "the first view is admitted"
    );

    let mut second = connect(&server);
    second.hello().await;
    assert_eq!(
        attach_session(&mut second, "session:views").await["result"]["kind"],
        "attach",
        "the second view is admitted"
    );

    let mut third = connect(&server);
    third.hello().await;
    let refused = attach_session(&mut third, "session:views").await;
    assert_eq!(
        refused["error"]["code"], -32025,
        "the third view of the same session is refused by name: {refused}"
    );
    assert_eq!(
        refused["error"]["errorName"], "subscription_quota_exceeded",
        "{refused}"
    );
    // §9.1 "保持": the connection survives the refusal and is still usable.
    let pong = third
        .call("ping", json!({"nonce": "after-subscription-refusal"}))
        .await;
    assert_eq!(pong["result"]["kind"], "ping", "{pong}");
}

/// The default window is a default, not a cap.
///
/// D4.5-A7 lowered the default `retentionEvents` from 100 000 to 10 000 because the
/// measured working set is O(retained events). The negative control that matters: a
/// caller who *states* 100 000 still gets 100 000, and the refusal carries the number it
/// was given — no silent clamp to the new default.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_retention_window_is_honoured_and_never_clamped_to_the_default() {
    let mut limits = pet_rpc::Limits::default();
    assert_ne!(
        limits.retention_events, 100_000,
        "the point of this control is that the default is no longer 100 000"
    );
    limits.retention_events = 100_000;
    let (backend, _server, mut client) = start(limits).await;
    client.hello().await;
    for sequence in 1..=5 {
        backend.push_event(event(sequence, "note"));
    }
    backend.prune_below(4);
    let response = client
        .call(
            "session.attach",
            json!({
                "identity": identity().to_value(),
                "cursor": {"mode": "from_sequence", "instanceId": "instance:stub", "instanceEpoch": 7, "sequence": 1},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    assert_eq!(response["error"]["code"], -32010, "{response}");
    assert_eq!(
        response["error"]["data"]["retention"]["retentionEvents"], 100_000,
        "an explicitly stated window is the caller's: {response}"
    );
}

#[tokio::test]
async fn delegated_approval_keeps_child_identity_and_rejects_expired_parent() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;
    let mut request = approval_request("request:delegated");
    let parent = identity();
    request.identity.session_id = "session:child".into();
    request.identity.branch_id = "branch:child".into();
    request.identity.turn_id = Some("turn:child".into());
    let cancel = pet_kernel::CancelToken::new();
    request.delegation = Some(pet_loop::ApprovalDelegation::new(
        parent.clone(),
        "task:child".into(),
        cancel.clone(),
    ));
    let fanout = server.fanout();
    let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
    let frame = client.read_frame().await.unwrap();
    assert_eq!(frame["params"]["identity"]["turnId"], "turn:child");
    assert_eq!(
        frame["params"]["delegation"]["parentIdentity"]["turnId"],
        parent.turn_id.unwrap()
    );
    cancel.cancel("parent_cancel", "2026-11-16T00:00:00.000Z");
    let reply = waiter.await.unwrap();
    assert_eq!(
        reply.reason.as_deref(),
        Some("parent_delegation_unavailable")
    );
    assert_ne!(reply.decision, pet_rpc::ApprovalFanoutDecision::Allow);
}

#[tokio::test]
async fn delegated_approval_only_the_actual_receiver_can_answer_child_five_dimensions() {
    let (_backend, server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    attach_for_approvals(&mut client).await;
    let mut request = approval_request("request:child-allow");
    request.identity.session_id = "session:child".into();
    request.identity.branch_id = "branch:child".into();
    request.identity.turn_id = Some("turn:child".into());
    request.delegation = Some(pet_loop::ApprovalDelegation::new(
        identity(),
        "task:child".into(),
        pet_kernel::CancelToken::new(),
    ));
    let child = request
        .identity
        .clone()
        .with_operation(&request.operation_id)
        .with_request(&request.request_id);
    let fanout = server.fanout();
    let waiter = tokio::spawn(async move { fanout.request_approval(request).await });
    client.read_frame().await.unwrap();
    let params = json!({"identity":child.to_value(),"requestId":"request:child-allow","decision":"allow","approvalRevision":1,"targetDigest":sha256_digest(b"args")});
    let wrong=client.call("approval.respond",json!({"identity":identity().with_operation("operation:op1").with_request("request:child-allow").to_value(),"requestId":"request:child-allow","decision":"allow","approvalRevision":1,"targetDigest":sha256_digest(b"args")})).await;
    assert_eq!(wrong["error"]["code"], -32042);
    assert!(!waiter.is_finished());
    let accepted = client.call("approval.respond", params).await;
    assert_eq!(accepted["result"]["resolved"], true);
    let reply = waiter.await.unwrap();
    assert_eq!(reply.decision, ApprovalFanoutDecision::Allow);
    assert!(reply.responder_connection_id.is_some());
    assert!(reply.reason.is_none());
}

// ---------------------------------------------------------------------------
// H0-W69-D1: the product's per-child stop (`task.cancel`) and its read
// ---------------------------------------------------------------------------

/// A task port that answers from a tiny in-memory record, so these tests are about the
/// **protocol** (does the identity reach the port, is the shape right, is a refusal a result)
/// and not about the task service, which has its own six cases in `pet-harness`.
struct StubTaskPort {
    /// `taskId` → `(parentTurnId, parentSessionId)`.
    owned: Mutex<BTreeMap<String, (String, String)>>,
    /// Every `(turnId, sessionId, taskId)` the port was handed, in order.
    seen: Mutex<Vec<(String, String, String)>>,
}

impl StubTaskPort {
    fn new(owned: &[(&str, &str, &str)]) -> Arc<StubTaskPort> {
        Arc::new(StubTaskPort {
            owned: Mutex::new(
                owned
                    .iter()
                    .map(|(task, turn, session)| {
                        (task.to_string(), (turn.to_string(), session.to_string()))
                    })
                    .collect(),
            ),
            seen: Mutex::new(Vec::new()),
        })
    }

    fn claim(&self, params: &Value) -> Result<(String, String, String), RpcFault> {
        let identity: Identity = serde_json::from_value(params["identity"].clone())
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error.to_string()))?;
        let task_id = params["taskId"].as_str().unwrap_or_default().to_string();
        let turn = identity.turn_id.clone().unwrap_or_default();
        self.seen.lock().expect("seen").push((
            turn.clone(),
            identity.session_id.clone(),
            task_id.clone(),
        ));
        let owned = self.owned.lock().expect("owned");
        if let Some((owner_turn, owner_session)) = owned.get(&task_id) {
            if owner_turn != &turn || owner_session != &identity.session_id {
                return Err(RpcFault::new(
                    RpcCode::NotAttached,
                    format!("task `{task_id}` belongs to `{owner_turn}`"),
                )
                .with_data(json!({"reason": "not_your_child"})));
            }
        }
        Ok((turn, identity.session_id, task_id))
    }
}

impl pet_rpc::TaskPort for StubTaskPort {
    /// `task.list` has its own file (`tests/task_list.rs`); this stub answers the shape so the
    /// trait is complete and the protocol tests keep being about read/cancel.
    fn list(&self, params: &Value) -> Result<Value, RpcFault> {
        let identity: Identity = serde_json::from_value(params["identity"].clone())
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error.to_string()))?;
        let turn = identity.turn_id.clone().unwrap_or_default();
        let owned = self.owned.lock().expect("owned");
        let children: Vec<Value> = owned
            .iter()
            .filter(|(_, (parent, _))| parent == &turn)
            .map(|(task, (parent, _))| {
                json!({
                    "taskId": task,
                    "parentTurnId": parent,
                    "childSessionId": "session:child",
                    "workspaceMode": "read_only",
                    "phase": "running",
                    "reservedRequests": 2,
                    "lastProgress": Value::Null,
                    "result": Value::Null,
                })
            })
            .collect();
        Ok(json!({
            "kind": "taskList",
            "parentTurnId": turn,
            "maxChildren": 2,
            "workRequestLimit": 2,
            "poolRequestLimit": 3,
            "children": children,
        }))
    }

    fn read(&self, params: &Value) -> Result<Value, RpcFault> {
        let (_, _, task_id) = self.claim(params)?;
        Ok(json!({
            "kind": "taskRead",
            "taskId": task_id,
            "parentTurnId": "turn:t1",
            "childSessionId": "session:child",
            "workspaceMode": "read_only",
            "phase": "running",
            "reservedRequests": 2,
            "wallClockMs": 600_000,
            "toolTimeMs": 300_000,
            "toolTimeSpentMs": 12,
            "toolTimeExhausted": false,
            "toolCalls": [{
                "tool": "fs.read",
                "targetKind": "file",
                "target": "a.txt",
                "outcome": "succeeded",
                "durationMs": 12,
            }],
            "toolCallsKnown": true,
            "toolCallsTruncated": false,
            "result": null,
        }))
    }

    fn cancel<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            let (_, _, task_id) = self.claim(params)?;
            let reason = params["reason"].as_str().unwrap_or("user_stop").to_string();
            Ok(json!({
                "kind": "taskCancel",
                "taskId": task_id,
                "parentTurnId": "turn:t1",
                "accepted": true,
                "reason": "cancel_requested",
                "phaseBefore": "running",
                "phase": "settled",
                "cancelRequested": true,
                "settled": true,
                "drained": true,
                "quiescent": true,
                "processesStillRunning": Vec::<String>::new(),
                "note": format!("the cancel was requested ({reason}) and the child settled"),
            }))
        })
    }

    fn resume<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            // The same ownership claim `read` and `cancel` make: a stub that skipped it would
            // hide the one thing these tests are about.
            let (_, _, task_id) = self.claim(params)?;
            Ok(json!({
                "kind": "taskResume",
                "taskId": task_id,
                "parentTurnId": "turn:t1",
                // The session `read` answers with: a resume continues that child, it does not
                // start a new one under its id.
                "childSessionId": "session:child",
                "status": "running",
                "queued": false,
            }))
        })
    }
}

fn task_params(turn: &str, task_id: &str) -> Value {
    json!({
        "identity": identity().with_turn(turn).to_value(),
        "taskId": task_id,
    })
}

#[tokio::test(flavor = "multi_thread")]
async fn the_parent_turn_of_a_child_cancel_reaches_the_task_port_intact() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubTaskPort::new(&[("task:7-0001", "turn:t1", "session:s1")]);
    backend.serve_tasks(Arc::clone(&port) as Arc<dyn pet_rpc::TaskPort>);

    let reply = client
        .call("task.cancel", task_params("turn:t1", "task:7-0001"))
        .await;
    assert!(
        reply.get("error").is_none(),
        "task.cancel is a dispatchable method: {reply}"
    );
    assert_eq!(reply["result"]["kind"], "taskCancel");
    assert_eq!(reply["result"]["accepted"], true);
    assert_eq!(reply["result"]["reason"], "cancel_requested");
    assert_eq!(reply["result"]["settled"], true);
    // The A2 defect this rule exists for: an RPC layer that parses the identity and then
    // drops it. The port must see both the parent turn and the caller's session.
    assert_eq!(
        port.seen.lock().expect("seen").clone(),
        vec![(
            "turn:t1".to_string(),
            "session:s1".to_string(),
            "task:7-0001".to_string()
        )],
        "the identity the caller sent is what the port checks ownership against"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_child_cancel_naming_another_turn_is_refused_with_not_attached() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubTaskPort::new(&[("task:7-0001", "turn:t1", "session:s1")]);
    backend.serve_tasks(Arc::clone(&port) as Arc<dyn pet_rpc::TaskPort>);

    let reply = client
        .call("task.cancel", task_params("turn:other", "task:7-0001"))
        .await;
    assert_eq!(
        reply["error"]["code"], -32042,
        "a child owned by another turn is a scope refusal, not a fact about the child: {reply}"
    );
    assert_eq!(reply["error"]["data"]["reason"], "not_your_child");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_task_request_without_a_parent_turn_or_a_task_id_is_invalid_params() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.serve_tasks(StubTaskPort::new(&[]) as Arc<dyn pet_rpc::TaskPort>);

    let no_turn = client
        .call(
            "task.read",
            json!({
                "identity": Identity::new(
                    "profile:stub",
                    "instance:stub",
                    7,
                    "backend:local-harness",
                    "session:s1",
                    "branch:b1",
                ).to_value(),
                "taskId": "task:7-0001"
            }),
        )
        .await;
    assert_eq!(no_turn["error"]["code"], -32602, "{no_turn}");
    assert_eq!(no_turn["error"]["data"]["reason"], "identity_turn_missing");

    let no_task = client
        .call(
            "task.cancel",
            json!({"identity": identity().with_turn("turn:t1").to_value()}),
        )
        .await;
    assert_eq!(no_task["error"]["code"], -32602, "{no_task}");
    assert_eq!(no_task["error"]["data"]["reason"], "task_id_missing");
}

#[tokio::test(flavor = "multi_thread")]
async fn the_child_tool_log_travels_on_task_read_and_not_through_the_turn_stream() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    backend.serve_tasks(
        StubTaskPort::new(&[("task:7-0001", "turn:t1", "session:s1")])
            as Arc<dyn pet_rpc::TaskPort>,
    );

    let reply = client
        .call("task.read", task_params("turn:t1", "task:7-0001"))
        .await;
    let result = &reply["result"];
    assert_eq!(result["kind"], "taskRead", "{reply}");
    assert_eq!(result["phase"], "running");
    let calls = result["toolCalls"].as_array().expect("tool calls");
    assert_eq!(calls.len(), 1, "{reply}");
    assert_eq!(calls[0]["tool"], "fs.read");
    assert_eq!(calls[0]["target"], "a.txt");
    assert_eq!(calls[0]["outcome"], "succeeded");
    assert_eq!(calls[0]["durationMs"], 12);
    assert!(
        calls[0].get("arguments").is_none(),
        "no argument text: {reply}"
    );
    assert_eq!(result["toolCallsKnown"], true);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_backend_without_a_task_port_says_so_instead_of_inventing_children() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let reply = client
        .call("task.read", task_params("turn:t1", "task:7-0001"))
        .await;
    assert_eq!(reply["error"]["code"], -32601, "{reply}");
    assert_eq!(
        reply["error"]["data"]["implementedIn"], "pet-harness",
        "the refusal names who does implement it: {reply}"
    );
}

// ---------------------------------------------------------------------------
// F3 Task 2: `task.resume`, the product's way to continue a child
// ---------------------------------------------------------------------------

/// `task.resume` names one child of one parent turn, exactly like `task.read`, plus the new
/// instruction. The port must see the same identity, and the receipt must name the **same**
/// child session — a resume that answered with a different one would be a second child wearing
/// the first one's id, which is the one thing "继续这个孩子" must not mean.
#[tokio::test(flavor = "multi_thread")]
async fn task_resume_reaches_the_port_with_the_parent_identity_and_the_prompt() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubTaskPort::new(&[("task:7-0001", "turn:t1", "session:s1")]);
    backend.serve_tasks(Arc::clone(&port) as Arc<dyn pet_rpc::TaskPort>);

    let mut params = task_params("turn:t1", "task:7-0001");
    params["prompt"] = json!("把结论写成两行");
    let reply = client.call("task.resume", params).await;
    assert!(
        reply.get("error").is_none(),
        "task.resume is a dispatchable method: {reply}"
    );
    assert_eq!(reply["result"]["kind"], "taskResume", "{reply}");
    assert_eq!(reply["result"]["taskId"], "task:7-0001", "{reply}");
    assert_eq!(
        reply["result"]["childSessionId"], "session:child",
        "the child keeps its own session: {reply}"
    );
    assert_eq!(reply["result"]["status"], "running", "{reply}");
    assert_eq!(reply["result"]["queued"], false, "{reply}");
    assert_eq!(
        port.seen.lock().expect("seen").clone(),
        vec![(
            "turn:t1".to_string(),
            "session:s1".to_string(),
            "task:7-0001".to_string()
        )],
        "the identity the caller sent is what the port checks ownership against"
    );
}

/// The two refusals that are about the **call**, not about the child: no prompt (a resume
/// without a new instruction would be the same job run twice), and another turn's child.
#[tokio::test(flavor = "multi_thread")]
async fn a_task_resume_without_a_prompt_or_from_another_turn_is_refused() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubTaskPort::new(&[("task:7-0001", "turn:t1", "session:s1")]);
    backend.serve_tasks(Arc::clone(&port) as Arc<dyn pet_rpc::TaskPort>);

    let no_prompt = client
        .call("task.resume", task_params("turn:t1", "task:7-0001"))
        .await;
    assert_eq!(no_prompt["error"]["code"], -32602, "{no_prompt}");
    assert_eq!(
        no_prompt["error"]["data"]["reason"], "prompt_missing",
        "{no_prompt}"
    );
    let blank = client
        .call(
            "task.resume",
            json!({
                "identity": identity().with_turn("turn:t1").to_value(),
                "taskId": "task:7-0001",
                "prompt": "   ",
            }),
        )
        .await;
    assert_eq!(blank["error"]["code"], -32602, "{blank}");
    assert_eq!(
        blank["error"]["data"]["reason"], "prompt_missing",
        "{blank}"
    );
    assert!(
        port.seen.lock().expect("seen").is_empty(),
        "a call refused for its shape never asks the port"
    );

    let mut stranger = task_params("turn:other", "task:7-0001");
    stranger["prompt"] = json!("继续");
    let reply = client.call("task.resume", stranger).await;
    assert_eq!(
        reply["error"]["code"], -32042,
        "another turn's child is a scope refusal: {reply}"
    );
    assert_eq!(reply["error"]["data"]["reason"], "not_your_child");
}

// ---------------------------------------------------------------------------
// L1 §16.6: the product's view of the services this deployment is running
// ---------------------------------------------------------------------------

/// One call the port was handed: `(method, sessionId, taskId, expectedRevision)`.
type SeenCall = (String, String, String, Option<u64>);

/// A background port whose answers are canned, so these cases are about the **protocol**: does
/// the page's identity reach the port, is the `bg-<n>` shape checked before any lookup, does a
/// refusal arrive as a refusal, and does an idempotent decision say so.
struct StubBackgroundPort {
    /// Every call the port was handed, in order.
    seen: Mutex<Vec<SeenCall>>,
    /// `taskId` → revision, for the two services this stub holds.
    revisions: Mutex<BTreeMap<String, u64>>,
}

impl StubBackgroundPort {
    fn new() -> Arc<StubBackgroundPort> {
        Arc::new(StubBackgroundPort {
            seen: Mutex::new(Vec::new()),
            revisions: Mutex::new(BTreeMap::from([
                ("bg-1".to_string(), 1u64),
                ("bg-2".to_string(), 4u64),
            ])),
        })
    }

    fn note(
        &self,
        method: &str,
        identity: &Identity,
        task_id: &str,
        expected: Option<u64>,
    ) -> Result<u64, RpcFault> {
        self.seen.lock().expect("seen").push((
            method.to_string(),
            identity.session_id.clone(),
            task_id.to_string(),
            expected,
        ));
        let revisions = self.revisions.lock().expect("revisions");
        let Some(revision) = revisions.get(task_id) else {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!("this session holds no background process {task_id:?}"),
            )
            .with_data(json!({"reason": "unknown_task", "taskId": task_id})));
        };
        Ok(*revision)
    }
}

fn background_stream() -> Value {
    json!({
        "text": "listening",
        "keptBytes": 9,
        "omittedBytes": 0,
        "complete": false,
        "blobRef": null,
        "blobError": null,
        "readWith": "blob.read",
        "chunkBytes": 65536,
        "logBytes": 9,
        "missingChunks": 0,
        "chunks": [],
    })
}

impl pet_rpc::BackgroundPort for StubBackgroundPort {
    fn list(&self, identity: &Identity) -> Result<Value, RpcFault> {
        self.seen.lock().expect("seen").push((
            "list".to_string(),
            identity.session_id.clone(),
            String::new(),
            None,
        ));
        Ok(json!({
            "kind": "backgroundList",
            "ownerSessionId": identity.session_id,
            "processes": [{
                "taskId": "bg-1",
                "state": "running",
                "stopReason": null,
                "ownedByThisTurn": false,
                "turnId": "turn:t1",
                "ownerScope": "session",
                "ownerSessionId": identity.session_id,
                "revision": 2,
                "retainedAt": "2026-11-18T00:00:00.000Z",
                "userActionEventRef": "event:background-retention-1-0",
                "deadlineAt": null,
                "deadlineScope": "session_end",
                "keepAlive": {"requested": true, "granted": true, "grantSource": "user"},
                "pid": 4242,
                "program": "node",
                "resolvedExecutable": "C:/node.exe",
                "args": ["server.js"],
                "cwd": "C:/work",
                "startedAt": "2026-11-18T00:00:00.000Z",
                "ageMs": 1000,
                "lifetimeMs": 600000,
                "exitCode": null,
                "activeProcesses": 1,
                "stdout": background_stream(),
                "stderr": background_stream(),
            }],
            "runningCount": 1,
            "quiescent": false,
            "captureLimitBytes": 1048576,
            "chunkBytes": 65536,
            "maxProcesses": 4,
        }))
    }

    fn read(&self, identity: &Identity, task_id: &str) -> Result<Value, RpcFault> {
        self.note("read", identity, task_id, None)?;
        Ok(json!({"kind": "backgroundService", "service": {"taskId": task_id}}))
    }

    fn retain(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault> {
        let revision = self.note("retain", identity, task_id, expected_revision)?;
        Ok(json!({
            "kind": "backgroundRetain",
            "taskId": task_id,
            "ownerScope": "session",
            "ownerSessionId": identity.session_id,
            "revision": revision + 1,
            "state": "running",
            "duplicate": false,
            "deadlineScope": "session_end",
        }))
    }

    fn stop(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault> {
        let revision = self.note("stop", identity, task_id, expected_revision)?;
        Ok(json!({
            "kind": "backgroundStop",
            "taskId": task_id,
            "ownerScope": "session",
            "ownerSessionId": identity.session_id,
            "revision": revision + 1,
            "state": "stopped",
            "duplicate": false,
            "deadlineScope": "session_end",
        }))
    }
}

fn background_identity() -> Identity {
    Identity::new(
        "profile:stub",
        "instance:stub",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
}

#[tokio::test(flavor = "multi_thread")]
async fn the_background_view_reaches_the_port_with_the_pages_identity_and_no_turn() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubBackgroundPort::new();
    backend.serve_background(Arc::clone(&port) as Arc<dyn pet_rpc::BackgroundPort>);

    let reply = client
        .call(
            "background.list",
            json!({"identity": background_identity().to_value()}),
        )
        .await;
    assert!(reply.get("error").is_none(), "{reply}");
    assert_eq!(reply["result"]["kind"], "backgroundList");
    assert_eq!(reply["result"]["quiescent"], false);
    assert_eq!(reply["result"]["processes"][0]["ownerScope"], "session");
    assert_eq!(
        reply["result"]["processes"][0]["keepAlive"]["grantSource"], "user",
        "the answer says who granted the retain, and it is never the model: {reply}"
    );

    // A decision names the revision it read, and the port receives it verbatim.
    let reply = client
        .call(
            "background.retain",
            json!({
                "identity": background_identity().to_value(),
                "taskId": "bg-1",
                "expectedRevision": 2,
            }),
        )
        .await;
    assert!(reply.get("error").is_none(), "{reply}");
    assert_eq!(reply["result"]["kind"], "backgroundRetain");
    let reply = client
        .call(
            "background.stop",
            json!({"identity": background_identity().to_value(), "taskId": "bg-2"}),
        )
        .await;
    assert!(reply.get("error").is_none(), "{reply}");
    assert_eq!(reply["result"]["kind"], "backgroundStop");
    let reply = client
        .call(
            "background.read",
            json!({"identity": background_identity().to_value(), "taskId": "bg-1"}),
        )
        .await;
    assert!(reply.get("error").is_none(), "{reply}");
    assert_eq!(reply["result"]["kind"], "backgroundService");

    assert_eq!(
        port.seen.lock().expect("seen").clone(),
        vec![
            (
                "list".to_string(),
                "session:s1".to_string(),
                String::new(),
                None
            ),
            (
                "retain".to_string(),
                "session:s1".to_string(),
                "bg-1".to_string(),
                Some(2)
            ),
            (
                "stop".to_string(),
                "session:s1".to_string(),
                "bg-2".to_string(),
                None
            ),
            (
                "read".to_string(),
                "session:s1".to_string(),
                "bg-1".to_string(),
                None
            ),
        ],
        "the page's identity is what the port decides on, and no turn is invented"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_background_id_that_is_not_a_bg_id_is_refused_before_any_lookup() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubBackgroundPort::new();
    backend.serve_background(Arc::clone(&port) as Arc<dyn pet_rpc::BackgroundPort>);

    for (task_id, reason) in [
        (json!("task:7-1"), "task_id_shape"),
        (json!("bg-"), "task_id_shape"),
        (json!("bg-1x"), "task_id_shape"),
        (json!(""), "task_id_missing"),
    ] {
        let reply = client
            .call(
                "background.retain",
                json!({"identity": background_identity().to_value(), "taskId": task_id}),
            )
            .await;
        assert_eq!(reply["error"]["code"], -32602, "{task_id}: {reply}");
        assert_eq!(
            reply["error"]["data"]["reason"], reason,
            "{task_id}: {reply}"
        );
    }
    assert!(
        port.seen.lock().expect("seen").is_empty(),
        "a malformed id never reaches the port"
    );

    // A refusal about the object is a result the page can show, not a lookup failure.
    let reply = client
        .call(
            "background.retain",
            json!({"identity": background_identity().to_value(), "taskId": "bg-9"}),
        )
        .await;
    assert_eq!(reply["error"]["code"], -32602, "{reply}");
    assert_eq!(reply["error"]["data"]["reason"], "unknown_task", "{reply}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_background_method_from_a_backend_without_the_port_says_so() {
    let (_backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let reply = client
        .call(
            "background.list",
            json!({"identity": background_identity().to_value()}),
        )
        .await;
    assert_eq!(reply["error"]["code"], -32601, "{reply}");
    assert_eq!(reply["error"]["data"]["implementedIn"], "pet-harness");
}

/// The declared `backgroundTaskId` is `bg-` and **1–12 digits, exactly**.
///
/// A padded id used to be trimmed into a real one, so `" bg-1"` reached the service `bg-1`: the
/// caller was answered about a service it had not named, and the answer looked authoritative. The
/// declaration has no padding, so neither does the check — and the check runs before the lookup,
/// which is why the port sees nothing at all.
#[tokio::test(flavor = "multi_thread")]
async fn a_background_id_is_matched_exactly_and_never_padded_into_a_real_one() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubBackgroundPort::new();
    backend.serve_background(Arc::clone(&port) as Arc<dyn pet_rpc::BackgroundPort>);

    for method in ["background.read", "background.retain", "background.stop"] {
        for task_id in [
            json!(" bg-1"),
            json!("bg-1 "),
            json!("\tbg-1\n"),
            // Thirteen digits: past the ceiling the declaration names.
            json!("bg-1234567890123"),
        ] {
            let reply = client
                .call(
                    method,
                    json!({"identity": background_identity().to_value(), "taskId": task_id}),
                )
                .await;
            assert_eq!(
                reply["error"]["code"], -32602,
                "{method} {task_id}: {reply}"
            );
            assert_eq!(
                reply["error"]["data"]["reason"], "task_id_shape",
                "{method} {task_id}: {reply}"
            );
        }
    }
    assert!(
        port.seen.lock().expect("seen").is_empty(),
        "a shape refusal is answered before the registry is consulted: {:?}",
        port.seen.lock().expect("seen")
    );

    // The twelve-digit ceiling itself is a real id, and reaches the lookup.
    let reply = client
        .call(
            "background.read",
            json!({
                "identity": background_identity().to_value(),
                "taskId": "bg-123456789012",
            }),
        )
        .await;
    assert_eq!(
        reply["error"]["data"]["reason"], "unknown_task",
        "twelve digits is inside the declared shape, so the refusal is about the object: {reply}"
    );
    assert_eq!(
        port.seen.lock().expect("seen").len(),
        1,
        "and it did reach the port"
    );
}

/// The declared `expectedRevision` is `minimum: 1`, and `0` is not "some revision".
///
/// `as_u64()` accepted `0` and carried it into the business layer, where the only thing it could
/// mean is a revision that cannot exist. It is refused at the boundary instead — before the port
/// is called — so a client that sends it learns it sent an impossible value, rather than a
/// revision conflict about a state it never read.
#[tokio::test(flavor = "multi_thread")]
async fn an_expected_revision_below_one_is_refused_before_the_decision() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let port = StubBackgroundPort::new();
    backend.serve_background(Arc::clone(&port) as Arc<dyn pet_rpc::BackgroundPort>);

    for method in ["background.retain", "background.stop"] {
        for revision in [json!(0), json!(-1), json!(1.5), json!("2")] {
            let reply = client
                .call(
                    method,
                    json!({
                        "identity": background_identity().to_value(),
                        "taskId": "bg-1",
                        "expectedRevision": revision,
                    }),
                )
                .await;
            assert_eq!(
                reply["error"]["code"], -32602,
                "{method} {revision}: {reply}"
            );
            assert_eq!(
                reply["error"]["data"]["reason"], "expected_revision_shape",
                "{method} {revision}: {reply}"
            );
        }
    }
    assert!(
        port.seen.lock().expect("seen").is_empty(),
        "an impossible revision never becomes a decision: {:?}",
        port.seen.lock().expect("seen")
    );

    // Revision 1 is the floor the declaration names, and it arrives as itself.
    let reply = client
        .call(
            "background.retain",
            json!({
                "identity": background_identity().to_value(),
                "taskId": "bg-1",
                "expectedRevision": 1,
            }),
        )
        .await;
    assert!(reply.get("error").is_none(), "{reply}");
    // Omitting it, and sending `null`, both mean "act on whatever is current".
    for params in [
        json!({"identity": background_identity().to_value(), "taskId": "bg-1"}),
        json!({
            "identity": background_identity().to_value(),
            "taskId": "bg-1",
            "expectedRevision": Value::Null,
        }),
    ] {
        let reply = client.call("background.stop", params).await;
        assert!(reply.get("error").is_none(), "{reply}");
    }
    assert_eq!(
        port.seen.lock().expect("seen").clone(),
        vec![
            (
                "retain".to_string(),
                "session:s1".to_string(),
                "bg-1".to_string(),
                Some(1)
            ),
            (
                "stop".to_string(),
                "session:s1".to_string(),
                "bg-1".to_string(),
                None
            ),
            (
                "stop".to_string(),
                "session:s1".to_string(),
                "bg-1".to_string(),
                None
            ),
        ]
    );
}

// ---------------------------------------------------------------------------
// session.compact concurrency and the oversize-response boundary
// ---------------------------------------------------------------------------

/// Sends `session.compact` without waiting for the answer and returns the id used.
async fn send_compact(client: &mut Client, session: &str) -> u64 {
    let id = client.next_id;
    client.next_id += 1;
    client
        .send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": "session.compact",
            "params": {"sessionId": session, "branchId": "branch:b1"},
        }))
        .await;
    id
}

/// Reads one frame, failing with a named timeout instead of hanging if none arrives.
async fn next_frame(client: &mut Client) -> Value {
    tokio::time::timeout(Duration::from_secs(6), client.read_frame())
        .await
        .expect("timed out waiting for a server frame")
        .expect("the connection closed while a frame was expected")
}

/// Reads until the response for `id` arrives, ignoring anything else on the way.
async fn read_response(client: &mut Client, id: u64) -> Value {
    loop {
        let frame = next_frame(client).await;
        if frame.get("id") == Some(&json!(id)) {
            return frame;
        }
    }
}

/// Sends one ping without waiting for its answer and returns its id.
async fn send_ping(client: &mut Client) -> u64 {
    let id = client.next_id;
    client.next_id += 1;
    client
        .send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": "ping",
            "params": {},
        }))
        .await;
    id
}

/// A compaction is a long model call. While it runs, the same connection must still
/// read and answer control traffic — the defect this pins: the read loop awaited the
/// compact inline, so a `session.sideQuestionCancel` queued behind it was answered
/// only after the model call finished, if the client was still there at all.
#[tokio::test(flavor = "multi_thread")]
async fn a_slow_compact_does_not_block_a_side_question_cancel() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    let compact_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the compaction must start");

    let cancel = tokio::time::timeout(
        Duration::from_secs(5),
        client.call(
            "session.sideQuestionCancel",
            json!({
                "sessionId": "session:s1",
                "sideQuestionId": "side-question:sq1",
                "branchId": "branch:b1",
            }),
        ),
    )
    .await
    .expect("the cancel must be answered while the compaction is still running");
    assert_eq!(cancel["result"]["kind"], "sideQuestionCancel", "{cancel}");
    assert_eq!(
        backend.side_question_cancels.load(Ordering::SeqCst),
        1,
        "the cancel must reach the backend while the compaction is still running: {cancel}"
    );

    gate.release.notify_one();
    let reply = read_response(&mut client, compact_id).await;
    assert_eq!(reply["id"], json!(compact_id), "{reply}");
    assert_eq!(reply["result"]["status"], "compacted", "{reply}");
}

/// Ordinary requests stay serialised on the connection loop: while a compact runs in
/// the background, pings sent back-to-back are answered in request order, and the
/// compact's own answer carries its original id exactly once.
#[tokio::test(flavor = "multi_thread")]
async fn a_slow_compact_keeps_ordinary_methods_ordered_and_answers_each_id_once() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    let compact_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the compaction must start");

    let first_ping = send_ping(&mut client).await;
    let second_ping = send_ping(&mut client).await;
    let first = next_frame(&mut client).await;
    let second = next_frame(&mut client).await;
    assert_eq!(first["id"], json!(first_ping), "{first}");
    assert_eq!(second["id"], json!(second_ping), "{second}");
    assert_eq!(first["result"]["kind"], "ping", "{first}");
    assert_eq!(second["result"]["kind"], "ping", "{second}");

    gate.release.notify_one();
    let compact = read_response(&mut client, compact_id).await;
    assert_eq!(compact["id"], json!(compact_id), "{compact}");
    assert_eq!(compact["result"]["status"], "compacted", "{compact}");

    // A following request must not find a duplicate compact reply queued in front of it.
    let later_ping = send_ping(&mut client).await;
    let later = next_frame(&mut client).await;
    assert_eq!(
        later["id"],
        json!(later_ping),
        "the compact answer must have been sent exactly once: {later}"
    );
    assert_eq!(later["result"]["kind"], "ping", "{later}");
}

/// The other half of the lifecycle: when the client goes away mid-compaction, the
/// run must be torn down with the connection. A compact that outlives its connection
/// is a detached model call — nobody can cancel it and nobody receives its answer.
#[tokio::test(flavor = "multi_thread")]
async fn a_disconnect_aborts_the_in_flight_compact() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    let _compact_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the compaction must start");

    drop(client);
    tokio::time::timeout(Duration::from_secs(5), gate.dropped.notified())
        .await
        .expect("disconnecting must abort the compaction, not detach it");
}

/// EOF is a disconnect too: the read loop must observe it while the compact is still
/// running, abort the backend run, and enqueue no frame on the closing lanes.
#[tokio::test(flavor = "multi_thread")]
async fn an_eof_aborts_the_in_flight_compact_and_sends_nothing_after() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    let _compact_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the compaction must start");

    client
        .stream
        .shutdown()
        .await
        .expect("shutting down the client write half must signal EOF");
    tokio::time::timeout(Duration::from_secs(5), gate.dropped.notified())
        .await
        .expect("EOF must abort the compaction, not detach it");

    let mut buffer = [0u8; 64];
    let read = tokio::time::timeout(Duration::from_secs(5), client.stream.read(&mut buffer))
        .await
        .expect("the server must close the connection after EOF")
        .expect("read from the server");
    assert_eq!(
        read,
        0,
        "no frame may be sent after the lanes close: {:?}",
        String::from_utf8_lossy(&buffer[..read])
    );
}

/// While one compact is running, a second request on the same connection is still
/// handed to the backend: per-branch overlap is the backend's decision and returns
/// the contract's structured `status="alreadyRunning"`, not an invented connection
/// refusal. Once the first finishes, a later compact runs normally.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_compact_while_one_runs_reaches_the_backend_and_is_not_refused() {
    let (backend, _server, mut client) = start(pet_rpc::Limits::default()).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    let first_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the first compaction must start");

    let second_id = send_compact(&mut client, "session:s1").await;
    let second = read_response(&mut client, second_id).await;
    assert_eq!(second["id"], json!(second_id), "{second}");
    assert!(second.get("error").is_none(), "{second}");
    assert_eq!(second["result"]["kind"], "sessionCompact", "{second}");
    assert_eq!(second["result"]["status"], "alreadyRunning", "{second}");

    gate.release.notify_one();
    let first = read_response(&mut client, first_id).await;
    assert_eq!(first["id"], json!(first_id), "{first}");
    assert_eq!(first["result"]["status"], "compacted", "{first}");

    let next_gate = backend.arm_compact(json!({"kind": "compact", "status": "compacted"}));
    next_gate.release.notify_one();
    let third_id = send_compact(&mut client, "session:s1").await;
    let third = read_response(&mut client, third_id).await;
    assert_eq!(third["result"]["status"], "compacted", "{third}");
}

/// A legal side question whose request frame sits exactly at `maxFrameBytes` still
/// has a result (question echoed plus answer) that cannot fit one outbound frame.
/// The run succeeded, but the response used to become an anonymous `server.notice`,
/// so the caller's open request id was never answered. The send boundary must answer
/// that id with an explicit error instead, without truncating a success or inventing
/// a second framing protocol.
#[tokio::test(flavor = "multi_thread")]
async fn a_legal_side_question_near_the_frame_limit_gets_a_correlated_oversize_error() {
    const MAX_FRAME: usize = 4096;
    let mut limits = pet_rpc::Limits::test_small();
    limits.max_frame_bytes = MAX_FRAME as u64;
    let (backend, _server, mut client) = start(limits).await;
    client.hello().await;
    backend.set_side_question_answer(&"a".repeat(1000));

    let id = client.next_id;
    client.next_id += 1;
    let base = serde_json::to_vec(&json!({
        "jsonrpc": "2.0",
        "id": id,
        "method": "session.sideQuestion",
        "params": {"sessionId": "session:s1", "question": ""},
    }))
    .expect("serialize request envelope")
    .len()
        + 1;
    let question_len = MAX_FRAME - base;
    assert!(
        question_len > 3000,
        "the boundary question must sit near maxFrameBytes: {question_len} bytes"
    );
    let request = json!({
        "jsonrpc": "2.0",
        "id": id,
        "method": "session.sideQuestion",
        "params": {"sessionId": "session:s1", "question": "q".repeat(question_len)},
    });
    assert_eq!(
        serde_json::to_vec(&request)
            .expect("serialize request")
            .len()
            + 1,
        MAX_FRAME,
        "the inbound request must be a legal frame at the byte limit"
    );
    client.send(&request).await;

    let reply = read_response(&mut client, id).await;
    assert_eq!(reply["jsonrpc"], "2.0", "{reply}");
    assert_eq!(reply["id"], json!(id), "{reply}");
    assert_eq!(reply["error"]["code"], -32030, "{reply}");
    assert_eq!(reply["error"]["errorName"], "frame_too_large", "{reply}");
    assert_eq!(
        reply["error"]["data"]["reason"], "result_exceeds_frame",
        "the refusal must name why the result never arrived: {reply}"
    );
    assert!(reply.get("result").is_none(), "{reply}");
    assert!(
        serde_json::to_vec(&reply).expect("serialize reply").len() < MAX_FRAME,
        "the correlated error reply must itself fit one frame"
    );

    // The connection stays usable and no second frame (a chunk or a second reply)
    // answers the oversize request: the next frame must be this ping's answer.
    let ping_id = send_ping(&mut client).await;
    let ping = next_frame(&mut client).await;
    assert_eq!(
        ping["id"],
        json!(ping_id),
        "the error reply must be the only frame answering the oversize result: {ping}"
    );
    assert_eq!(ping["result"]["kind"], "ping", "{ping}");
}

/// The same boundary on the compaction path: the run finishes, the result is one
/// legal value, and it simply does not fit one frame. The answer must still be
/// correlated — an error reply with the request's id, not a notice nobody can match.
#[tokio::test(flavor = "multi_thread")]
async fn an_oversize_compact_result_is_answered_with_the_request_id() {
    let mut limits = pet_rpc::Limits::test_small();
    limits.max_frame_bytes = 4096;
    let (backend, _server, mut client) = start(limits).await;
    client.hello().await;
    let gate = backend.arm_compact(json!({"kind": "compact", "summary": "s".repeat(8000)}));
    let compact_id = send_compact(&mut client, "session:s1").await;
    tokio::time::timeout(Duration::from_secs(5), gate.started.notified())
        .await
        .expect("the compaction must start");
    gate.release.notify_one();

    let reply = read_response(&mut client, compact_id).await;
    assert_eq!(reply["jsonrpc"], "2.0", "{reply}");
    assert_eq!(reply["id"], json!(compact_id), "{reply}");
    assert_eq!(reply["error"]["code"], -32030, "{reply}");
    assert_eq!(reply["error"]["errorName"], "frame_too_large", "{reply}");
    assert_eq!(
        reply["error"]["data"]["reason"], "result_exceeds_frame",
        "{reply}"
    );
    assert!(reply.get("result").is_none(), "{reply}");

    let ping_id = send_ping(&mut client).await;
    let ping = next_frame(&mut client).await;
    assert_eq!(
        ping["id"],
        json!(ping_id),
        "the error reply must be the only frame answering the oversize result: {ping}"
    );
    assert_eq!(ping["result"]["kind"], "ping", "{ping}");
}
