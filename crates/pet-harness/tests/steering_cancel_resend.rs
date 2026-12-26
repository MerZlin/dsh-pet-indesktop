//! F10: a steering submission accepted before Stop, then resent with the same submission id and
//! payload during cancellation, must answer from its durable pending/receipt state. It must never
//! append `undelivered`, and its body must enter the branch exactly once whichever side of the
//! publication gate goes first.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const WAIT: Duration = Duration::from_secs(20);
const CORRECTION: &str = "keep this cancelled steering once";

struct Root(PathBuf);

impl Drop for Root {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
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

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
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
            match tokio::time::timeout(Duration::from_secs(20), self.stream.read(&mut chunk)).await
            {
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
        self.send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .await;
        let deadline = Instant::now() + WAIT;
        loop {
            let frame = self.read_frame().await.expect("response frame");
            if frame.get("id").and_then(Value::as_u64) == Some(id) {
                return frame;
            }
            assert!(Instant::now() < deadline, "deadline waiting for {method}");
        }
    }

    async fn hello(&mut self) {
        let answer = self
            .call(
                "hello",
                json!({
                    "protocolVersion": "ipc/1",
                    "minProtocolVersion": "ipc/1",
                    "clientKind": "test",
                    "clientVersion": "1",
                    "features": [{"name": "plan-revision-v1", "required": true}],
                    "transport": "in-process-duplex",
                }),
            )
            .await;
        assert_eq!(answer["result"]["kind"], "hello", "{answer}");
    }
}

struct Fixture {
    _root: Root,
    harness: Arc<Harness>,
    server: Arc<pet_rpc::Server>,
    identity: Identity,
    client: Client,
}

impl Fixture {
    async fn new(label: &str) -> Fixture {
        Self::with_tool(label, 60_000).await
    }

    async fn with_tool(label: &str, sleep_ms: u64) -> Fixture {
        let root = Root(std::env::temp_dir().join(format!(
            "pet-steering-cancel-resend-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        )));
        let workspace = root.0.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.sleep".to_string(),
                arguments: json!({"ms": sleep_ms}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("after the cancelled tool"),
        ]);
        let mut config = HarnessConfig::new(root.0.join("store"), &workspace);
        config.profile_id = format!(
            "profile:steer-cancel-resend-{label}-{}",
            pet_kernel::time::now_epoch_millis()
        );
        config.test_tools = true;
        if label.starts_with("retention-") {
            config.limits.retention_events = 1000;
            config.limits.retention_seconds = 3600;
        }
        let harness = Arc::new(
            Harness::open(config)
                .expect("harness opens")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(Arc::new(ScriptedProvider::new(script))),
        );
        let mut identity = harness.instance_identity();
        identity.session_id = format!("session:steer-cancel-resend-{label}");
        identity.branch_id = "branch:main".into();
        let server = harness.server();
        let client = connect(&server).await;
        Fixture {
            _root: root,
            harness,
            server,
            identity,
            client,
        }
    }

    async fn second_client(&self) -> Client {
        connect(&self.server).await
    }

    async fn submit_primary(&mut self) -> String {
        let answer = self
            .client
            .call(
                "session.submit",
                json!({
                    "identity": self.identity.to_value(),
                    "submission": {
                        "submissionId": "submission:cancel-resend-primary",
                        "payload": {"text": "hold the turn open in a tool"},
                    },
                }),
            )
            .await;
        assert!(answer.get("error").is_none(), "{answer}");
        let turn = answer["result"]["receipt"]["turnId"]
            .as_str()
            .expect("primary turn id")
            .to_string();
        wait_until(WAIT, || {
            self.harness
                .store()
                .read_all_events(&self.identity.session_id, &self.identity.branch_id)
                .expect("events")
                .iter()
                .any(|event| {
                    event.category == Category::OperationTransition
                        && event.identity.turn_id.as_deref() == Some(turn.as_str())
                        && event.payload["toState"] == "started"
                })
        })
        .await;
        turn
    }

    async fn submit_steering(&mut self, turn: &str) -> Value {
        let answer = self
            .client
            .call(
                "session.submit",
                json!({
                    "identity": self.identity.to_value(),
                    "submission": {
                        "submissionId": "submission:cancel-resend-steer",
                        "payload": {
                            "turnId": turn,
                            "intentKind": "steering",
                            "text": CORRECTION,
                        },
                    },
                }),
            )
            .await;
        assert!(answer.get("error").is_none(), "{answer}");
        answer
    }

    async fn cancel(&mut self, turn: &str) {
        let answer = self
            .client
            .call(
                "turn.cancel",
                json!({
                    "identity": self.identity.with_turn(turn).to_value(),
                    "reason": "user_stop",
                }),
            )
            .await;
        assert!(answer.get("error").is_none(), "{answer}");
    }

    async fn wait_terminal(&self, turn: &str) {
        wait_until(WAIT, || {
            self.harness
                .store()
                .turn(turn)
                .ok()
                .flatten()
                .is_some_and(|row| row.terminal_event_id.is_some())
        })
        .await;
    }

    fn assert_one_materialization(&self, turn: &str) {
        self.assert_materialized(turn, "deferred");
    }

    fn assert_materialized(&self, turn: &str, status: &str) {
        let events = self
            .harness
            .store()
            .read_all_events(&self.identity.session_id, &self.identity.branch_id)
            .expect("events");
        let intents: Vec<_> = events
            .iter()
            .filter(|event| {
                event.category == Category::UserIntent
                    && event.payload["submissionId"] == "submission:cancel-resend-steer"
                    && event.payload["intentKind"] == "steering"
            })
            .collect();
        assert_eq!(
            intents.len(),
            1,
            "the steering body must materialize exactly once: {intents:?}"
        );
        let digest = intents[0].payload["contentRef"]["digest"]
            .as_str()
            .expect("content digest");
        assert_eq!(
            self.harness.store().get_blob(digest).expect("blob"),
            CORRECTION.as_bytes()
        );
        let statuses: Vec<&str> = events
            .iter()
            .filter(|event| {
                event.category == Category::SteeringReceipt
                    && event.payload["submissionId"] == "submission:cancel-resend-steer"
            })
            .map(|event| event.payload["status"].as_str().expect("receipt status"))
            .collect();
        assert_eq!(
            statuses,
            vec!["accepted", status],
            "receipt history must be monotonic and never pass through undelivered"
        );
        assert!(events
            .iter()
            .all(|event| !(event.category == Category::SteeringReceipt
                && event.payload["status"] == "undelivered")));
        let dedup = pet_kernel::DedupKey::from_identity(
            &self.identity.with_turn(turn),
            "submission:cancel-resend-steer",
        );
        let pending = self
            .harness
            .store()
            .pending_steering(&dedup)
            .expect("pending read")
            .expect("pending row");
        assert_eq!(pending.state, status);
        assert_eq!(pending.target_turn_id, turn);
    }
}

async fn connect(server: &Arc<pet_rpc::Server>) -> Client {
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let server = Arc::clone(server);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    client.hello().await;
    client
}

async fn wait_until(timeout: Duration, mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + timeout;
    while !ready() {
        assert!(Instant::now() < deadline, "observable state deadline");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

async fn resend_steering_faults_or_answers(
    client: &mut Client,
    identity: &Identity,
    turn: &str,
) -> Value {
    client
        .call(
            "session.submit",
            json!({
                "identity": identity.to_value(),
                "submission": {
                    "submissionId": "submission:cancel-resend-steer",
                    "payload": {
                        "turnId": turn,
                        "intentKind": "steering",
                        "text": CORRECTION,
                    },
                },
            }),
        )
        .await
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cancelled_steering_resend_keeps_its_durable_state_in_both_gate_orders() {
    let _guard = SERIAL.lock().await;
    // Order 1: the resend grabs the publication gate before the closing flush.
    {
        let mut fixture = Fixture::new("resend-first").await;
        let turn = fixture.submit_primary().await;
        let first = fixture.submit_steering(&turn).await;
        assert_eq!(
            first["result"]["receipt"]["deliveryStatus"]["status"], "accepted",
            "{first}"
        );
        let before_gate =
            pet_kernel::failpoint::arm(pet_loop::recovery::STEERING_FLUSH_BEFORE_GATE);
        fixture.cancel(&turn).await;
        assert!(
            before_gate.wait_hit(WAIT),
            "the closing flush must reach the publication gate seam"
        );
        let resent =
            resend_steering_faults_or_answers(&mut fixture.client, &fixture.identity, &turn).await;
        assert!(resent.get("error").is_none(), "{resent}");
        assert_eq!(
            resent["result"]["receipt"]["deliveryStatus"]["status"], "accepted",
            "the pending admission answers from its original state: {resent}"
        );
        assert_eq!(
            resent["result"]["receipt"]["turnId"], turn,
            "the pending admission still names its target turn: {resent}"
        );
        assert_eq!(
            resent["result"]["duplicateOf"], first["result"]["receipt"]["receiptId"],
            "{resent}"
        );
        before_gate.release();
        fixture.wait_terminal(&turn).await;
        fixture.assert_one_materialization(&turn);
    }

    // Order 2: the closing flush takes the publication gate first; the resend waits for it.
    {
        let mut fixture = Fixture::new("flush-first").await;
        let turn = fixture.submit_primary().await;
        let first = fixture.submit_steering(&turn).await;
        assert_eq!(
            first["result"]["receipt"]["deliveryStatus"]["status"], "accepted",
            "{first}"
        );
        let at_gate = pet_kernel::failpoint::arm(pet_loop::recovery::STEERING_FLUSH_AT_GATE);
        let reject_gate =
            pet_kernel::failpoint::arm(pet_loop::recovery::STEERING_REJECT_BEFORE_GATE);
        fixture.cancel(&turn).await;
        assert!(
            at_gate.wait_hit(WAIT),
            "the closing flush must hold the publication gate before writing"
        );
        let mut second = fixture.second_client().await;
        let identity = fixture.identity.clone();
        let resend_turn = turn.clone();
        let resend = tokio::spawn(async move {
            resend_steering_faults_or_answers(&mut second, &identity, &resend_turn).await
        });
        assert!(
            reject_gate.wait_hit(WAIT),
            "the resend must reach the gate seam while the flush holds the gate"
        );
        reject_gate.release();
        at_gate.release();
        let resent = resend.await.expect("resend finishes");
        assert!(resent.get("error").is_none(), "{resent}");
        assert_eq!(
            resent["result"]["receipt"]["deliveryStatus"]["status"], "deferred",
            "the archived receipt answers the resend: {resent}"
        );
        assert_eq!(
            resent["result"]["duplicateOf"], first["result"]["receipt"]["receiptId"],
            "{resent}"
        );
        fixture.wait_terminal(&turn).await;
        fixture.assert_one_materialization(&turn);

        // A retry after the flush archived the admission still answers from the durable receipt.
        let events_before = fixture
            .harness
            .store()
            .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
            .expect("events")
            .len();
        let archived =
            resend_steering_faults_or_answers(&mut fixture.client, &fixture.identity, &turn).await;
        assert!(archived.get("error").is_none(), "{archived}");
        assert_eq!(
            archived["result"]["receipt"]["deliveryStatus"]["status"], "deferred",
            "an archived steering receipt is returned on retry: {archived}"
        );
        assert_eq!(
            archived["result"]["duplicateOf"], first["result"]["receipt"]["receiptId"],
            "{archived}"
        );
        assert_eq!(
            fixture
                .harness
                .store()
                .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
                .expect("events")
                .len(),
            events_before,
            "a retry of the archived steering receipt appends nothing"
        );
        fixture.assert_one_materialization(&turn);
    }
}

// The cancellation test arms process-wide flush failpoints.
static SERIAL: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn drained_after_retention() {
    retention_resend("drained").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn deferred_after_retention() {
    retention_resend("deferred").await;
}

async fn retention_resend(status: &str) {
    let _guard = SERIAL.lock().await;
    let (_root, original, first, before, live) = std::thread::scope(|scope| {
        scope
            .spawn(|| {
                let (data, server, harness) = tokio::runtime::Runtime::new()
                    .unwrap()
                    .block_on(run_until_eviction(status));
                assert!(server.upgrade().is_none(), "old RPC server still alive");
                assert!(harness.upgrade().is_none(), "old backend still alive");
                data
            })
            .join()
            .unwrap()
    });
    let mut config = HarnessConfig::new(_root.0.join("store"), _root.0.join("workspace"));
    config.profile_id = original.profile_id.clone();
    let reopened = Arc::new(Harness::open(config).unwrap());
    let mut identity = reopened.instance_identity();
    identity.session_id = original.session_id.clone();
    identity.branch_id = original.branch_id.clone();
    let turn = first["result"]["receipt"]["turnId"].as_str().unwrap();
    let mut client = connect(&reopened.server()).await;
    let restart = resend_steering_faults_or_answers(&mut client, &identity, turn).await;
    reopened.detach_fanout();
    check_evicted(&reopened, &original);
    for reply in [&live, &restart] {
        assert_eq!(
            reply["result"]["duplicateOf"], first["result"]["receipt"]["receiptId"],
            "{reply}"
        );
        assert_eq!(
            reply["result"]["receipt"]["turnId"], turn,
            "live={live} restart={restart}"
        );
        assert_eq!(
            reply["result"]["receipt"]["deliveryStatus"],
            before["result"]["receipt"]["deliveryStatus"],
            "live={live} restart={restart}"
        );
    }
}

async fn run_until_eviction(
    status: &str,
) -> (
    (Root, Identity, Value, Value, Value),
    std::sync::Weak<pet_rpc::Server>,
    std::sync::Weak<Harness>,
) {
    let cancel = status == "deferred";
    let mut f = Fixture::with_tool(
        &format!("retention-{status}"),
        if cancel { 60_000 } else { 1000 },
    )
    .await;
    let turn = f.submit_primary().await;
    let first = f.submit_steering(&turn).await;
    assert_eq!(
        first["result"]["receipt"]["deliveryStatus"]["status"],
        "accepted"
    );
    if cancel {
        f.cancel(&turn).await;
    }
    f.wait_terminal(&turn).await;
    let before = f.submit_steering(&turn).await;
    let delivery = &before["result"]["receipt"]["deliveryStatus"];
    assert_eq!(delivery["status"], status);
    assert_eq!(delivery["reason"].is_string(), cancel);
    f.assert_materialized(&turn, status);
    f.harness
        .store()
        .prune_at(Some(
            pet_kernel::time::now_epoch_millis() as u128 + 7_200_000,
        ))
        .unwrap();
    assert_eq!(first["result"]["receipt"]["turnId"], turn);
    assert_eq!(before["result"]["receipt"]["turnId"], turn);
    check_evicted(&f.harness, &f.identity);
    let live = f.submit_steering(&turn).await;
    check_evicted(&f.harness, &f.identity);
    f.harness.detach_fanout();
    (
        (f._root, f.identity, first, before, live),
        Arc::downgrade(&f.server),
        Arc::downgrade(&f.harness),
    )
}

fn check_evicted(h: &Harness, original: &Identity) {
    let events = h
        .store()
        .read_all_events(&original.session_id, &original.branch_id)
        .unwrap();
    assert!(!events.iter().any(|e| matches!(
        e.category,
        Category::SteeringReceipt | Category::UserIntent
    ) && e.payload["submissionId"]
        == "submission:cancel-resend-steer"));
}
