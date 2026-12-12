use std::sync::Arc;
use std::time::Duration;

use pet_harness::goals::{GoalBudget, GoalRecord, GoalService, GoalStatus};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::OperationState;
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{CancelToken, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::{Backend, RpcCode};
use serde_json::{json, Value};
use tokio::io::{
    AsyncBufReadExt, AsyncWriteExt, BufReader, DuplexStream, Lines, ReadHalf, WriteHalf,
};
use tokio::sync::Notify;

const WAIT: Duration = Duration::from_secs(20);

struct TestRoot(std::path::PathBuf);

impl Drop for TestRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

struct Fixture {
    harness: Arc<Harness>,
    root: TestRoot,
    identity: Identity,
}

impl Fixture {
    fn new(provider: Arc<dyn Provider>) -> Self {
        Self::with_script(|_| provider)
    }

    fn with_script(provider: impl FnOnce(&std::path::Path) -> Arc<dyn Provider>) -> Self {
        static NEXT: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let root = TestRoot(std::env::temp_dir().join(format!(
            "pet-exceptional-{}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        )));
        let workspace = root.0.join("workspace");
        std::fs::create_dir_all(&workspace).unwrap();
        let provider = provider(&workspace);
        let mut config = HarnessConfig::new(root.0.join("store"), workspace);
        config.workspace_id = "workspace:exceptional".into();
        let harness = Arc::new(
            Harness::open(config)
                .unwrap()
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(provider),
        );
        let mut identity = harness.instance_identity();
        identity.session_id = format!("session:{}", root.0.file_name().unwrap().to_str().unwrap());
        identity.branch_id = "branch:main".into();
        Self {
            root,
            harness,
            identity,
        }
    }

    fn sql(&self) -> rusqlite::Connection {
        rusqlite::Connection::open(pet_store::schema::db_path(&self.root.0.join("store"))).unwrap()
    }

    fn submit(&self, id: &str, payload: Value) -> Result<Option<String>, pet_rpc::RpcFault> {
        let receipt = self.harness.accept(&self.identity, id, &payload, None)?;
        self.harness
            .start_turn(&self.identity, receipt.receipt(), id, &payload)
    }

    async fn rpc(&self) -> Client {
        let server = pet_rpc::Server::new(self.harness.clone());
        self.harness.attach_fanout(server.clone());
        self.connect(server).await
    }

    async fn connect(&self, server: Arc<pet_rpc::Server>) -> Client {
        let (client, peer) = tokio::io::duplex(65536);
        let task = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
        let (reader, writer) = tokio::io::split(client);
        let mut client = Client {
            harness: Arc::clone(&self.harness),
            task,
            lines: BufReader::new(reader).lines(),
            writer,
        };
        client.call(1, "hello", json!({"protocolVersion":"ipc/1","minProtocolVersion":"ipc/1","clientKind":"test","clientVersion":"1","transport":"windows-named-pipe","features":[]})).await;
        client.call(2, "session.attach", json!({"identity":self.identity.to_value(),"cursor":{"mode":"resume","instanceId":self.identity.instance_id,"instanceEpoch":self.identity.instance_epoch,"sequence":0},"subscription":{"wantDisplay":false,"streams":[],"wantDiagnostics":false}})).await;
        client
    }
}

struct Client {
    harness: Arc<Harness>,
    task: tokio::task::JoinHandle<std::io::Result<()>>,
    lines: Lines<BufReader<ReadHalf<DuplexStream>>>,
    writer: WriteHalf<DuplexStream>,
}

impl Drop for Client {
    fn drop(&mut self) {
        self.harness.attach_fanout(Arc::new(Disconnected));
        self.task.abort();
    }
}

struct Disconnected;
impl pet_rpc::Fanout for Disconnected {
    fn durable(&self, _: &pet_kernel::event::EventEnvelope) {}
    fn display(&self, _: pet_rpc::DisplayFanout) {}
    fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}
    fn request_approval<'a>(
        &'a self,
        _: pet_rpc::ApprovalFanoutRequest,
    ) -> BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
        Box::pin(async { panic!("test client is disconnected") })
    }
}

impl Client {
    async fn next(&mut self) -> Value {
        let line = tokio::time::timeout(WAIT, self.lines.next_line())
            .await
            .expect("RPC frame deadline")
            .unwrap()
            .expect("connection stays open");
        serde_json::from_str(&line).unwrap()
    }

    async fn call(&mut self, id: u64, method: &str, params: Value) -> Value {
        let frame = self.response(id, method, params).await;
        assert!(frame.get("error").is_none(), "{frame}");
        frame["result"].clone()
    }

    async fn response(&mut self, id: u64, method: &str, params: Value) -> Value {
        self.writer
            .write_all(
                format!(
                    "{}\n",
                    json!({"jsonrpc":"2.0","id":id,"method":method,"params":params})
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        loop {
            let frame = self.next().await;
            if frame["id"] == id {
                return frame;
            }
        }
    }

    async fn terminal(&mut self, turn: &str) -> Value {
        loop {
            let frame = self.next().await;
            let envelope = &frame["params"]["envelope"];
            if envelope["category"] == "turn_terminal" && envelope["identity"]["turnId"] == turn {
                assert_eq!(frame["params"]["delivery"], "live");
                return envelope.clone();
            }
        }
    }
}

#[derive(Default)]
struct PanicGate {
    started: Notify,
    unwind: Notify,
}

impl Provider for PanicGate {
    fn provider_id(&self) -> &str {
        "test:panic-gate"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8192,
        })
    }
    fn stream<'a>(
        &'a self,
        _: ProviderRequest,
        _: &'a mut dyn ProviderSink,
        _: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.started.notify_one();
            self.unwind.notified().await;
            panic!("fixture provider unwind");
        })
    }
}

#[tokio::test]
async fn connected_rpc_receives_the_same_terminal_published_by_panic_recovery() {
    let provider = Arc::new(PanicGate::default());
    let f = Fixture::new(provider.clone());
    let mut client = f.rpc().await;
    let result = client.call(3, "session.submit", json!({"identity":f.identity.to_value(),"submission":{"submissionId":"submission:panic","payload":{"text":"unwind"}}})).await;
    let turn = result["receipt"]["turnId"].as_str().unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    provider.unwind.notify_one();
    let live = client.terminal(turn).await;
    let durable = f
        .harness
        .store()
        .read_turn_terminal(&f.identity.session_id, &f.identity.branch_id, Some(turn))
        .unwrap()
        .unwrap();
    assert_eq!(live, serde_json::to_value(durable).unwrap());
    assert_eq!(live["payload"]["terminalState"], "failed");
}

// A persistent trigger calls this only at the Reconciled projection write. The
// auxiliary database lets a real competing SQLite writer block that exact statement
// without also blocking the preceding evidence audit or the old terminal transaction.
unsafe extern "C" fn check_reconcile_write_lock(
    context: *mut rusqlite::ffi::sqlite3_context,
    _: std::ffi::c_int,
    args: *mut *mut rusqlite::ffi::sqlite3_value,
) {
    use rusqlite::ffi::*;
    let mut db = std::ptr::null_mut();
    let path = sqlite3_value_text(*args).cast();
    let mut rc = sqlite3_open_v2(path, &mut db, SQLITE_OPEN_READWRITE, std::ptr::null());
    if rc == SQLITE_OK {
        rc = sqlite3_exec(
            db,
            c"BEGIN IMMEDIATE".as_ptr(),
            None,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        );
    }
    sqlite3_close(db);
    if rc == SQLITE_OK {
        sqlite3_result_null(context);
    } else {
        sqlite3_result_error_code(context, rc);
    }
}

unsafe extern "C" fn install_reconcile_write_lock(
    db: *mut rusqlite::ffi::sqlite3,
    _: *mut *mut std::ffi::c_char,
    _: *const rusqlite::ffi::sqlite3_api_routines,
) -> std::ffi::c_int {
    use rusqlite::ffi::*;
    sqlite3_create_function_v2(
        db,
        c"test_reconcile_write_lock".as_ptr(),
        1,
        SQLITE_UTF8 | SQLITE_INNOCUOUS,
        std::ptr::null_mut(),
        Some(check_reconcile_write_lock),
        None,
        None,
        None,
    )
}

#[derive(Default)]
struct ObservedSettlement(std::sync::Mutex<Vec<pet_kernel::event::EventEnvelope>>);

impl pet_loop::DisplaySink for ObservedSettlement {
    fn display(&self, _: pet_loop::DisplayUpdate<'_>) {}
    fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}
    fn durable(&self, event: &pet_kernel::event::EventEnvelope) {
        self.0.lock().unwrap().push(event.clone());
    }
}

#[tokio::test]
async fn machine_reconcile_write_lock_defers_terminal_until_retry_can_take_over() {
    use pet_kernel::event::Category;
    use pet_loop::recovery::{settle_live, SettlementCause};
    use rusqlite::ffi;

    // Register the trigger function on new SQLite connections, including the Store
    // writer. It has no effect on connections without this fixture's trigger.
    assert_eq!(
        unsafe { ffi::sqlite3_auto_extension(Some(install_reconcile_write_lock)) },
        ffi::SQLITE_OK
    );
    let provider = Arc::new(PanicGate::default());
    let f = Fixture::new(provider.clone());
    unsafe { ffi::sqlite3_cancel_auto_extension(Some(install_reconcile_write_lock)) };
    let mut client = f.rpc().await;
    let turn = f
        .submit("submission:locked-reconcile", json!({"text":"read"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();

    let file = f.harness.config().workspace.join("unchanged.txt");
    std::fs::write(&file, b"unchanged").unwrap();
    let operation = "operation:interrupted-read";
    let identity = f.identity.with_turn(&turn).with_operation(operation);
    let store = f.harness.store();
    store.append_events(vec![pet_store::NewEvent::new("event:interrupted-read", Category::ToolCall, &identity, json!({
        "operationId": operation, "toolName":"fs.read", "toolImplementationVersion":"1.0.0",
        "argumentsDigest":pet_kernel::canonical::sha256_digest(b"{}"), "effectClass":"read",
        "target":{"targetKind":"file", "normalizedTarget":pet_kernel::paths::display_path(&file),
            "versionState":"present", "targetVersion":pet_kernel::canonical::sha256_digest(b"unchanged")}
    }))]).unwrap();
    store
        .set_operation_state(&identity, operation, OperationState::Started, None)
        .unwrap();

    let lock_path = f.root.0.join("reconcile-lock.sqlite3");
    let mut locker = rusqlite::Connection::open(&lock_path).unwrap();
    let lock_path: String = locker
        .query_row("SELECT quote(?1)", [lock_path.to_str().unwrap()], |row| {
            row.get(0)
        })
        .unwrap();
    f.sql()
        .execute_batch(&format!(
            "CREATE TRIGGER lock_reconcile BEFORE UPDATE OF state ON operations \
        WHEN OLD.state = 'unknown' AND NEW.state = 'reconciled' \
        BEGIN SELECT test_reconcile_write_lock({lock_path}); END;"
        ))
        .unwrap();
    let lock = locker
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .unwrap();
    let observed = ObservedSettlement::default();
    // Hold the lock until the public recovery call returns, not for a guessed duration.
    let failure = settle_live(
        store,
        &f.identity,
        &turn,
        SettlementCause::RunnerPanicked,
        &observed,
        None,
    )
    .unwrap_err();
    let terminal = store
        .read_turn_terminal(&f.identity.session_id, &f.identity.branch_id, Some(&turn))
        .unwrap();
    assert!(
        terminal.is_none() && observed.0.lock().unwrap().iter().all(|event| event.category != Category::TurnTerminal),
        "blocked machine reconciliation published a terminal: {terminal:?}; recovery error: {failure:?}"
    );
    assert!(
        matches!(&failure, pet_loop::LoopError::Store(error) if error.is_lock_conflict()),
        "{failure:?}"
    );
    assert!(failure.to_string().contains("gave up after"), "{failure:?}");
    assert!(store.turn(&turn).unwrap().unwrap().terminal_state.is_none());
    assert_eq!(
        store.operation(operation).unwrap().unwrap().state,
        OperationState::Started
    );
    assert!(store
        .read_all_events(&f.identity.session_id, &f.identity.branch_id)
        .unwrap()
        .iter()
        .all(|event| event.category != Category::Delivery
            && event.category != Category::TurnTerminal));
    lock.rollback().unwrap();

    // Unwinding now makes Harness re-enter the same recovery path with real fanout
    // and the original branch claim still installed.
    provider.unwind.notify_one();
    let live = client.terminal(&turn).await;
    let durable = store
        .read_turn_terminal(&f.identity.session_id, &f.identity.branch_id, Some(&turn))
        .unwrap()
        .unwrap();
    assert_eq!(live, serde_json::to_value(&durable).unwrap());
    assert_eq!(live["payload"]["quiescence"]["sideEffectUnknown"], false);
    assert_eq!(live["payload"]["quiescence"]["executionQuiescent"], true);
    assert_eq!(
        store.operation(operation).unwrap().unwrap().state,
        OperationState::Reconciled
    );
    let events = store
        .read_all_events(&f.identity.session_id, &f.identity.branch_id)
        .unwrap();
    let closure = events
        .iter()
        .find(|event| {
            event.payload["operationId"] == operation && event.payload["toState"] == "reconciled"
        })
        .expect("durable machine closure");
    assert!(closure.sequence < durable.sequence);
    let next = f
        .submit("submission:take-over", json!({"text":"next"}))
        .unwrap()
        .unwrap();
    assert_ne!(next, turn);
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    provider.unwind.notify_one();
    client.terminal(&next).await;
}

#[tokio::test]
async fn steering_acknowledged_before_panic_has_a_durable_admission() {
    let provider = Arc::new(PanicGate::default());
    let f = Fixture::new(provider.clone());
    let turn = f
        .submit("submission:primary", json!({"text":"unwind"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    let submission = "submission:steer-before-panic";
    let payload = json!({"turnId":turn,"intentKind":"steering","text":"keep this correction"});
    assert_eq!(
        f.submit(submission, payload.clone()).unwrap().as_deref(),
        Some(turn.as_str())
    );
    provider.unwind.notify_one();
    until(|| {
        f.harness
            .running_turn(&f.identity.session_id, &f.identity.branch_id)
            .is_none()
    })
    .await;
    let receipt = f
        .harness
        .accept(&f.identity, submission, &payload, None)
        .unwrap();
    let result = receipt
        .receipt()
        .result_ref
        .as_deref()
        .expect("acknowledged correction has an admission after unwind");
    let intent = f.harness.store().event_by_id(result).unwrap().unwrap();
    assert_eq!(intent.identity.turn_id.as_deref(), Some(turn.as_str()));
    assert_eq!(
        intent.payload["contentRef"]["digest"],
        pet_kernel::canonical::sha256_digest(b"keep this correction")
    );
}

async fn until(mut ready: impl FnMut() -> bool) {
    tokio::time::timeout(WAIT, async {
        while !ready() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("observable state deadline");
}

fn scripted(turns: Vec<ScriptedTurn>) -> Arc<dyn Provider> {
    Arc::new(ScriptedProvider::new(Script::new(turns)))
}

#[tokio::test]
async fn failed_context_read_before_turn_row_leaves_the_submission_retryable() {
    let f = Fixture::new(scripted(vec![
        ScriptedTurn::text("seed"),
        ScriptedTurn::text("retry"),
    ]));
    let mut client = f.rpc().await;
    let seed = f
        .submit("submission:seed", json!({"text":"seed"}))
        .unwrap()
        .unwrap();
    let terminal = client.terminal(&seed).await;
    let event_id = terminal["eventId"].as_str().unwrap();
    let sql = f.sql();
    let envelope: String = sql
        .query_row(
            "SELECT envelope FROM events WHERE event_id = ?1",
            [event_id],
            |row| row.get(0),
        )
        .unwrap();
    sql.execute(
        "UPDATE events SET envelope = '{}' WHERE event_id = ?1",
        [event_id],
    )
    .unwrap();
    let payload = json!({"text":"retry me"});
    assert!(f.submit("submission:retry", payload.clone()).is_err());
    sql.execute(
        "UPDATE events SET envelope = ?1 WHERE event_id = ?2",
        [&envelope, event_id],
    )
    .unwrap();
    until(|| {
        f.harness
            .running_turn(&f.identity.session_id, &f.identity.branch_id)
            .is_none()
    })
    .await;
    let retried = f.submit("submission:retry", payload).unwrap().unwrap();
    client.terminal(&retried).await;
}

fn write_call(file: &std::path::Path) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".into(),
        arguments: json!({"path":pet_kernel::paths::display_path(file),"content":"changed"}),
        delay_ms: None,
    }])
}

#[tokio::test]
async fn ordinary_result_write_failure_quarantines_the_started_operation() {
    let f = Fixture::with_script(|workspace| {
        scripted(vec![write_call(&workspace.join("changed.txt"))])
    });
    let file = f.harness.config().workspace.join("changed.txt");
    let mut client = f.rpc().await;
    let sql = f.sql();
    sql.execute_batch("CREATE TRIGGER refuse_paired_result BEFORE INSERT ON events WHEN NEW.category = 'tool_result' AND json_extract(NEW.envelope, '$.payload.pairState') = 'paired' BEGIN SELECT RAISE(ABORT, 'test result write failure'); END;").unwrap();
    let turn = f
        .submit("submission:write", json!({"text":"write the file"}))
        .unwrap()
        .unwrap();
    let terminal = client.terminal(&turn).await;
    assert_eq!(std::fs::read_to_string(file).unwrap(), "changed");
    assert_eq!(terminal["payload"]["terminalState"], "failed");
    assert_eq!(
        terminal["payload"]["quiescence"]["executionQuiescent"],
        false
    );
    let operations = f.harness.store().operations_for_turn(&turn).unwrap();
    assert_eq!(operations.len(), 1);
    assert_eq!(operations[0].state, OperationState::Unknown);
    let fault = f
        .submit(
            "submission:blocked",
            json!({"text":"try taking the branch"}),
        )
        .unwrap_err();
    assert_eq!(fault.code, RpcCode::ProtocolViolation);
    assert_eq!(fault.data.unwrap()["quiescencePending"], true);
    let operation_id = operations[0].operation_id.clone();
    until(|| {
        f.harness
            .store()
            .turn(&turn)
            .unwrap()
            .is_some_and(|row| row.terminal_state.is_some())
    })
    .await;
    let report = f
        .harness
        .reconcile_operation(&pet_loop::ReconcileRequest {
            identity: f.identity.with_turn(&turn).with_operation(&operation_id),
            operation_id,
            resolved_state: pet_kernel::event::ResolvedState::Committed,
            note: Some("I inspected the bytes written by the tool".into()),
            evidence_ref: None,
            reconcile_owner: pet_kernel::event::ReconcileOwner::User,
            attestation: pet_kernel::event::Attestation::UserAttested,
        })
        .unwrap();
    assert!(report.claim_released);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn independent_goal_process_retains_the_branch_after_model_terminal() {
    let f = Fixture::with_script(|workspace| {
        scripted(vec![
            write_call(&workspace.join("note.txt")),
            ScriptedTurn::text("seeded rewind"),
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("after verification"),
        ])
    });
    let workspace = &f.harness.config().workspace;
    let path = workspace.join("note.txt");
    std::fs::write(&path, "original").unwrap();
    let script = if cfg!(windows) {
        std::fs::write(workspace.join("verify.cmd"), "@echo off\r\necho ready>..\\verify.started\r\n:wait\r\nif not exist ..\\verify.release goto wait\r\nexit /b 0\r\n").unwrap();
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "verify.cmd"])
    } else {
        json!([
            "/bin/sh",
            "-c",
            "echo ready > ../verify.started; while [ ! -f ../verify.release ]; do sleep 0.02; done"
        ])
    };
    let mut client = f.rpc().await;
    let source = f
        .submit("submission:source", json!({"text":"edit note"}))
        .unwrap()
        .unwrap();
    client.terminal(&source).await;
    let revision = f.harness.rewind_read(&f.identity, &source).unwrap()["revision"].clone();
    let restore =
        json!({"sourceTurnId":source,"expectedRevision":revision,"mutationId":"mutation:restore"});
    let goal_id = "goal:independent-verification";
    let service = GoalService::new(f.harness.store().clone());
    service.save(GoalRecord::create(goal_id, "verify the task", &f.harness.config().workspace_id, "config:test", serde_json::from_value(json!({"mode":"all","criteria":[{"id":"criterion:check","statement":"process check","kind":"check","required":true,"evidence":{"command":script,"cwd":".","timeoutMs":15000,"maxOutputBytes":4096,"expectedExit":0},"independence":"machine"}]})).unwrap(),GoalBudget::default(),true).unwrap(),None,"mutation:create").unwrap();
    let owner = f.harness.clone();
    let identity = f.identity.clone();
    let goal =
        tokio::spawn(async move { owner.run_goal(goal_id, identity, CancelToken::new()).await });
    until(|| f.root.0.join("verify.started").exists()).await;
    assert!(f
        .harness
        .running_turn(&f.identity.session_id, &f.identity.branch_id)
        .is_none());
    let replay = f
        .harness
        .run_goal(goal_id, f.identity.clone(), CancelToken::new())
        .await;
    let rewind = f.harness.rewind_restore(&f.identity, &restore);
    let submit = f.submit("submission:during-check", json!({"text":"must wait"}));
    std::fs::write(f.root.0.join("verify.release"), "release").unwrap();
    assert_eq!(rewind.unwrap_err().code, RpcCode::ProtocolViolation);
    assert!(
        replay.is_err(),
        "the same Goal must not enter verification a second time"
    );
    assert_eq!(submit.unwrap_err().code, RpcCode::ProtocolViolation);
    assert_eq!(
        tokio::time::timeout(WAIT, goal)
            .await
            .unwrap()
            .unwrap()
            .unwrap()
            .status,
        GoalStatus::Completed
    );
    let next = f
        .submit("submission:during-check", json!({"text":"must wait"}))
        .unwrap()
        .unwrap();
    client.terminal(&next).await;
}

#[path = "exceptional/terminal_boundary.rs"]
mod terminal_boundary;
