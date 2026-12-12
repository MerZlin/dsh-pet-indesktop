//! Who answered the approval, and what happens when nobody could be asked.
//!
//! `contracts/permission.md` P22 is explicit: `respondedBy ∈ {user, system_timeout,
//! policy}`, and `responseKind=expired` must be `system_timeout` or `policy`. The
//! bridge between the loop and the transport answered every fanout outcome with
//! `user`, so an approval that ran out of time — nobody was ever asked twice, and
//! nobody answered — was written to the durable record as "the user said so". A
//! client reading the store cannot tell a user's silence from a user's decision.
//!
//! The quota case is the same defect from the other side: §9.1 caps
//! `maxPendingApprovals` at 32 and says the turn fails closed with
//! `-32026 approval_quota_exceeded`. The refusal used to be folded into a plain
//! `deny` attributed to the user, with no frame on the wire, so a client could not
//! tell "nobody was asked" from "the human refused".
//!
//! Both tests drive the real path: the harness backend, a real `ServeStream`
//! connection, the loop, the store. Nothing is stubbed except the provider (a
//! scripted model), and the verdict is read from the store — the authoritative
//! record — not from the frame stream.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const SESSION: &str = "session:attribution";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-attribution-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// Two asks, then the answers: the second turn needs its own tool call because the
/// scripted provider hands out turns in order (an exhausted script repeats the last).
fn write_script(file: &Path) -> Script {
    let write = || {
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(file),
                "content": "written after the approval",
            }),
            delay_ms: None,
        }])
    };
    Script::new(vec![
        write(),
        write(),
        ScriptedTurn::text("done"),
        ScriptedTurn::text("done"),
    ])
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    /// The one server every client of this fixture connects to.
    server: Arc<pet_rpc::Server>,
    /// The file the scripted tool would write: its absence is the side-effect proof.
    file: PathBuf,
    client: Client,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn fixture(label: &str, approval_timeout_ms: u64, limits: pet_rpc::Limits) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let file = workspace.join("target.txt");
    let mut config = HarnessConfig::new(&root, &workspace);
    config.limits = limits;
    config.loop_config.approval_timeout_ms = approval_timeout_ms;
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Ask)
            .with_provider(Arc::new(ScriptedProvider::new(write_script(&file)))),
    );
    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let server_for_task = Arc::clone(&server);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server_for_task, server_side).await;
    });
    Fixture {
        root,
        harness,
        server,
        file,
        client: Client::new(client_side),
    }
}

impl Fixture {
    /// A second connection to the *same* endpoint. One `Server` per endpoint, so a
    /// second `harness.server()` would replace the fan-out instead of adding a peer.
    fn connect(&self) -> Client {
        let (server_side, client_side) = tokio::io::duplex(256 * 1024);
        let server = Arc::clone(&self.server);
        tokio::spawn(async move {
            let _ = pet_rpc::serve_stream(server, server_side).await;
        });
        Client::new(client_side)
    }

    fn identity(&self) -> Identity {
        let config = self.harness.config();
        Identity::new(
            &config.profile_id,
            &config.instance_id,
            config.instance_epoch,
            &config.backend_id,
            SESSION,
            BRANCH,
        )
    }

    async fn ready(&mut self) {
        let hello = self.client.hello().await;
        assert_eq!(hello["result"]["kind"], "hello", "{hello}");
        let identity = self.identity();
        let attach = self.client.attach(&identity).await;
        assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    }

    async fn submit(&mut self, submission_id: &str) -> Value {
        let identity = self.identity();
        self.client
            .submit(&identity, submission_id, "write the file")
            .await
    }

    /// The durable record of the permission decision, once the turn wrote it.
    fn permission_decision(&self) -> Option<Value> {
        self.permission_decision_for(SESSION)
    }

    fn permission_decision_for(&self, session: &str) -> Option<Value> {
        let events = self
            .harness
            .store()
            .read_events(session, BRANCH, 1, 500)
            .expect("read events");
        events
            .into_iter()
            .find(|event| event.category == Category::PermissionDecision)
            .map(|event| event.payload)
    }
}

/// P22: an approval nobody answered is `system_timeout`, never `user`.
#[tokio::test(flavor = "multi_thread")]
async fn an_expired_approval_is_recorded_as_answered_by_the_system() {
    let mut fixture = fixture("expiry", 300, pet_rpc::Limits::default()).await;
    fixture.ready().await;
    let submitted = fixture.submit("submission:expiry").await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let question = fixture
        .client
        .await_frame(Duration::from_secs(20), |frame| {
            frame["method"] == "approval.request"
        })
        .await;
    assert_eq!(question["method"], "approval.request", "{question}");

    // Nobody answers: the clock has to end this one.
    let deadline = Instant::now() + Duration::from_secs(30);
    let decision = loop {
        if let Some(payload) = fixture.permission_decision() {
            break payload;
        }
        assert!(
            Instant::now() < deadline,
            "the turn never recorded a permission decision"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    let approval = &decision["approval"];
    assert_eq!(
        approval["responseKind"], "expired",
        "an unanswered approval is expired: {decision}"
    );
    assert_eq!(
        approval["respondedBy"], "system_timeout",
        "P22: expired must be system_timeout (or policy), not a human answer: {decision}"
    );
}

/// §9.1 + B9: over `maxPendingApprovals` the refusal is named on the wire, and the
/// turn it belonged to fails closed — with an attribution that is not the user's.
#[tokio::test(flavor = "multi_thread")]
async fn the_approval_over_the_quota_is_named_on_the_wire_and_fails_closed() {
    // One pending approval is the cap, so the second turn cannot be asked at all.
    let limits = pet_rpc::Limits {
        max_pending_approvals: 1,
        ..pet_rpc::Limits::default()
    };
    let mut fixture = fixture("quota", 30_000, limits).await;
    fixture.ready().await;
    let first = fixture.submit("submission:quota-1").await;
    assert!(first.get("result").is_some(), "{first}");
    let question = fixture
        .client
        .await_frame(Duration::from_secs(20), |frame| {
            frame["method"] == "approval.request"
        })
        .await;
    assert_eq!(question["method"], "approval.request", "{question}");

    // A second session on the same endpoint, with the cap already consumed.
    let identity = fixture.identity();
    let second_session = Identity::new(
        &identity.profile_id,
        &identity.instance_id,
        identity.instance_epoch,
        &identity.backend_id,
        "session:attribution-second",
        BRANCH,
    );
    let attach = fixture.client.attach(&second_session).await;
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    let submitted = fixture
        .client
        .submit(&second_session, "submission:quota-2", "write the file")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let refusal = fixture
        .client
        .await_frame(Duration::from_secs(20), |frame| {
            frame.get("error").is_some()
        })
        .await;
    assert_eq!(
        refusal["error"]["code"], -32026,
        "the quota refusal needs its own code: {refusal}"
    );
    assert_eq!(
        refusal["error"]["errorName"], "approval_quota_exceeded",
        "{refusal}"
    );
    assert_eq!(
        refusal["error"]["data"]["turnOutcome"], "fail_closed",
        "{refusal}"
    );

    // The refused turn must have failed closed: no approval, no execution, and the
    // recorded attribution is policy — never the user who was never asked.
    let deadline = Instant::now() + Duration::from_secs(30);
    let decision = loop {
        let events = fixture
            .harness
            .store()
            .read_events("session:attribution-second", BRANCH, 1, 500)
            .expect("read events");
        if let Some(payload) = events
            .into_iter()
            .find(|event| event.category == Category::PermissionDecision)
            .map(|event| event.payload)
        {
            break payload;
        }
        assert!(
            Instant::now() < deadline,
            "the refused turn never recorded a permission decision"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    let approval = &decision["approval"];
    // §4.2: the record keeps the pre-approval `ask` (a human was asked); the approval
    // block is what carries the answer. Here the answer is the endpoint's own refusal.
    assert_eq!(approval["responseKind"], "denied", "{decision}");
    assert_eq!(
        approval["respondedBy"], "policy",
        "a quota refusal is the endpoint's decision, not the user's answer: {decision}"
    );
    let started = fixture
        .harness
        .store()
        .read_events("session:attribution-second", BRANCH, 1, 500)
        .expect("read events")
        .into_iter()
        .any(|event| {
            event.category == Category::OperationTransition && event.payload["toState"] == "started"
        });
    assert!(
        !started,
        "a turn that could not be asked must not start its side effect"
    );
    assert!(
        !fixture.file.exists(),
        "a fail-closed turn must leave no side effect on disk: {}",
        fixture.file.display()
    );
}

// ---------------------------------------------------------------------------
// The smallest client that can handshake, attach and submit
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

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
    }

    /// Reads one frame, or `None` when the peer closed or stayed quiet for 5 s.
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
        self.await_frame(Duration::from_secs(10), |frame| {
            frame.get("id") == Some(&json!(id))
        })
        .await
    }

    /// Reads notifications until the predicate matches, or panics at the deadline.
    async fn await_frame<F>(&mut self, limit: Duration, matches: F) -> Value
    where
        F: Fn(&Value) -> bool,
    {
        let deadline = Instant::now() + limit;
        while Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the connection ended while waiting for a frame");
            };
            if matches(&frame) {
                return frame;
            }
        }
        panic!("no matching frame arrived within {limit:?}");
    }

    async fn hello(&mut self) -> Value {
        self.call(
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
        .await
    }

    async fn attach(&mut self, identity: &Identity) -> Value {
        self.call(
            "session.attach",
            json!({
                "identity": identity.to_value(),
                "cursor": {
                    "mode": "live_only",
                    "instanceId": identity.instance_id,
                    "instanceEpoch": identity.instance_epoch,
                    "sequence": 0,
                },
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await
    }

    async fn submit(&mut self, identity: &Identity, submission_id: &str, text: &str) -> Value {
        self.call(
            "session.submit",
            json!({
                "identity": identity.to_value(),
                "submission": {
                    "submissionId": submission_id,
                    "payload": {"text": text},
                },
            }),
        )
        .await
    }
}

/// §9.1 + B9: the refusal has to reach the client that caused it, even when that
/// client never subscribed to anything.
///
/// The `-32026` frame used to be routed exactly like `approval.request`: to the
/// subscribers of the session and branch. A client that only calls `session.submit`
/// has no subscription, so it was not an audience for the frame, and the refusal
/// landed in the store while the wire stayed silent — the turn failed closed but the
/// client was never told. Routing to the connection that submitted the turn is the
/// narrow fix: that connection exists by construction, it is the one whose turn was
/// refused, and it is already the connection the client can read.
#[tokio::test(flavor = "multi_thread")]
async fn a_client_without_a_subscription_still_sees_the_quota_refusal() {
    let limits = pet_rpc::Limits {
        max_pending_approvals: 1,
        ..pet_rpc::Limits::default()
    };
    let mut fixture = fixture("quota-unsubscribed", 30_000, limits).await;
    // The attached client takes the only approval slot and keeps it: after this the
    // endpoint has no room to ask anybody, so every later turn fails closed.
    fixture.ready().await;
    let holder = fixture.submit("submission:quota-holder").await;
    assert!(holder.get("result").is_some(), "{holder}");
    let question = fixture
        .client
        .await_frame(Duration::from_secs(20), |frame| {
            frame["method"] == "approval.request"
        })
        .await;
    assert_eq!(question["method"], "approval.request", "{question}");

    // A second connection that never attaches. Submitting and reading its own
    // responses is the whole surface it has — which is what a headless client does.
    let identity = fixture.identity();
    let silent_session = "session:attribution-unsubscribed";
    let silent_identity = Identity::new(
        &identity.profile_id,
        &identity.instance_id,
        identity.instance_epoch,
        &identity.backend_id,
        silent_session,
        BRANCH,
    );
    let mut silent = fixture.connect();
    let hello = silent.hello().await;
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    let submitted = silent
        .submit(
            &silent_identity,
            "submission:quota-silent",
            "write the file",
        )
        .await;
    assert!(
        submitted.get("result").is_some(),
        "the turn is admitted first; the refusal comes when the tool asks: {submitted}"
    );

    let refusal = silent
        .await_frame(Duration::from_secs(20), |frame| {
            frame.get("error").is_some()
        })
        .await;
    assert_eq!(
        refusal["error"]["code"], -32026,
        "a client with no subscription must still be told the endpoint refused: {refusal}"
    );
    assert_eq!(
        refusal["error"]["errorName"], "approval_quota_exceeded",
        "{refusal}"
    );
    assert_eq!(
        refusal["error"]["data"]["turnOutcome"], "fail_closed",
        "{refusal}"
    );
    assert_eq!(
        refusal["id"],
        Value::Null,
        "the refusal answers no request, so it is a connection-level frame: {refusal}"
    );
    assert_eq!(
        refusal["error"]["data"]["identity"]["sessionId"], silent_session,
        "the frame names whose turn was refused, so it is not mistaken for a transport fault: {refusal}"
    );

    // §9.1: this code keeps the connection. A refusal a client can read is not a
    // reason to bury the connection, and the client must not have to reconnect.
    let ping = silent.call("ping", json!({"nonce": "after-refusal"})).await;
    assert_eq!(
        ping["result"]["nonce"], "after-refusal",
        "the connection stays usable after the refusal: {ping}"
    );

    // The refused turn must have failed closed: the endpoint's decision is on the
    // record, no operation started, and nothing was written to disk.
    let deadline = Instant::now() + Duration::from_secs(30);
    let decision = loop {
        if let Some(payload) = fixture.permission_decision_for(silent_session) {
            break payload;
        }
        assert!(
            Instant::now() < deadline,
            "the refused turn never recorded a permission decision"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    assert_eq!(decision["approval"]["responseKind"], "denied", "{decision}");
    assert_eq!(
        decision["approval"]["respondedBy"], "policy",
        "the endpoint refused; the user was never asked: {decision}"
    );
    let events = fixture
        .harness
        .store()
        .read_events(silent_session, BRANCH, 1, 500)
        .expect("read events");
    assert!(
        !events.iter().any(|event| {
            event.category == Category::OperationTransition && event.payload["toState"] == "started"
        }),
        "a turn that could not be asked must not start its side effect"
    );
    assert!(
        !fixture.file.exists(),
        "a fail-closed turn must leave no side effect on disk: {}",
        fixture.file.display()
    );
}
