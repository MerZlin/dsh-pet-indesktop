//! Round-3 regression: admission ownership, capacity with admitting slots, honest queued
//! cancellation, same-generation merge readiness, and publication-time wake.
//!
//! These tests drive the real `TurnChildRunner` over a loopback OpenAI-compatible endpoint so
//! children are genuinely resumable (they carry a real execution snapshot). Barriers are
//! explicit seams/channels; no sleep is used to synchronise.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::watch;

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::service::MergeReadiness;
use pet_harness::tasks::{
    child_workspace, ChildPhase, ChildRunner, ParentScope, RegisteredProcess, ResultKind,
    SpawnReceipt, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskRunnerParts, TaskService,
    TurnChildRunner, WorkspaceMode,
};
use pet_kernel::failpoint;
use pet_kernel::ports::{AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector, PermissionMode};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{LoopConfig, ProcessVerifier, RefusingBroker};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{Store, StoreOptions};
use pet_tools::background::BackgroundProcesses;

static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
const SESSION: &str = "session:parent";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";
const PROFILE: &str = "profile:r3";
const INSTANCE: &str = "instance:r3";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-astra-r3-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn parent_identity(turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

// ---------------------------------------------------------------------------
// Loopback child model: real HTTP, held per request until a permit is granted.
// ---------------------------------------------------------------------------

#[derive(Clone)]
enum TapMode {
    Text,
}

struct TapState {
    seen: Mutex<Vec<Value>>,
    permits: Mutex<Vec<String>>,
    active: AtomicUsize,
    peak: AtomicUsize,
    events: watch::Sender<u64>,
    seq: AtomicU64,
}

struct Tap {
    state: Arc<TapState>,
}

impl Tap {
    fn allow(&self, permits: usize) {
        for _ in 0..permits {
            self.state
                .permits
                .lock()
                .expect("tap permits")
                .push(String::new());
        }
        tap_event(&self.state);
    }

    fn allow_for(&self, needle: &str) {
        self.state
            .permits
            .lock()
            .expect("tap permits")
            .push(needle.to_string());
        tap_event(&self.state);
    }

    fn requests(&self) -> Vec<Value> {
        self.state.seen.lock().expect("tap").clone()
    }

    fn count(&self) -> usize {
        self.requests().len()
    }

    fn peak(&self) -> usize {
        self.state.peak.load(Ordering::SeqCst)
    }

    async fn wait_count(&self, want: usize) {
        let mut rx = self.state.events.subscribe();
        tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                if self.count() >= want {
                    return;
                }
                if rx.changed().await.is_err() {
                    return;
                }
            }
        })
        .await
        .unwrap_or_else(|_| panic!("tap never reached {want} requests (has {})", self.count()));
    }
}

struct TapWithUrl {
    tap: Tap,
    base_url: String,
}

async fn start_tap(_mode: TapMode) -> TapWithUrl {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback");
    let address = listener.local_addr().expect("address");
    let (events, _) = watch::channel(0u64);
    let state = Arc::new(TapState {
        seen: Mutex::new(Vec::new()),
        permits: Mutex::new(Vec::new()),
        active: AtomicUsize::new(0),
        peak: AtomicUsize::new(0),
        events,
        seq: AtomicU64::new(0),
    });
    let server_state = Arc::clone(&state);
    tokio::spawn(async move {
        loop {
            let Ok((mut stream, _)) = listener.accept().await else {
                return;
            };
            let state = Arc::clone(&server_state);
            tokio::spawn(async move {
                let Some((_path, body)) = read_one_request(&mut stream).await else {
                    return;
                };
                state.seen.lock().expect("tap").push(body.clone());
                let now_active = state.active.fetch_add(1, Ordering::SeqCst) + 1;
                state.peak.fetch_max(now_active, Ordering::SeqCst);
                tap_event(&state);
                let request_text = body.to_string();
                let mut rx = state.events.subscribe();
                loop {
                    let matched = {
                        let mut permits = state.permits.lock().expect("tap permits");
                        permits
                            .iter()
                            .position(|needle| needle.is_empty() || request_text.contains(needle))
                            .map(|index| permits.remove(index))
                    };
                    if matched.is_some() {
                        break;
                    }
                    if rx.changed().await.is_err() {
                        return;
                    }
                }
                let response = sse_response(&openai_text_stream(
                    "the child answered over the loopback stream",
                    120,
                    7,
                    20,
                ));
                state.active.fetch_sub(1, Ordering::SeqCst);
                tap_event(&state);
                let _ = stream.write_all(response.as_bytes()).await;
                let _ = stream.flush().await;
            });
        }
    });
    TapWithUrl {
        tap: Tap { state },
        base_url: format!("http://{address}/v1"),
    }
}

fn tap_event(state: &TapState) {
    let value = state.seq.fetch_add(1, Ordering::SeqCst) + 1;
    let _ = state.events.send(value);
}

fn sse_response(events: &str) -> String {
    format!(
        "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\nconnection: close\r\n\r\n{events}"
    )
}

fn openai_text_stream(text: &str, input: u64, output: u64, cached: u64) -> String {
    format!(
        "data: {}\n\ndata: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
        json!({
            "id": "chatcmpl-r3",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": null}],
        }),
        json!({
            "id": "chatcmpl-r3",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }),
        json!({
            "id": "chatcmpl-r3",
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {
                "prompt_tokens": input,
                "completion_tokens": output,
                "total_tokens": input + output,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        }),
    )
}

async fn read_one_request(stream: &mut tokio::net::TcpStream) -> Option<(String, Value)> {
    let mut buffer: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        let Some(head_at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") else {
            let read = stream.read(&mut chunk).await.ok()?;
            if read == 0 {
                return None;
            }
            buffer.extend_from_slice(&chunk[..read]);
            continue;
        };
        let head = String::from_utf8_lossy(&buffer[..head_at]).to_string();
        let path = head
            .lines()
            .next()
            .and_then(|line| line.split_whitespace().nth(1))
            .unwrap_or("")
            .to_string();
        let length: usize = head
            .lines()
            .find_map(|line| {
                let (name, value) = line.split_once(':')?;
                if name.eq_ignore_ascii_case("content-length") {
                    value.trim().parse().ok()
                } else {
                    None
                }
            })
            .unwrap_or(0);
        let body_at = head_at + 4;
        if buffer.len() >= body_at + length {
            let body = serde_json::from_slice::<Value>(&buffer[body_at..body_at + length])
                .unwrap_or(Value::Null);
            return Some((path, body));
        }
        let read = stream.read(&mut chunk).await.ok()?;
        if read == 0 {
            return None;
        }
        buffer.extend_from_slice(&chunk[..read]);
    }
}

// ---------------------------------------------------------------------------
// Fixture: real store, connections directory, TurnChildRunner, TaskService.
// ---------------------------------------------------------------------------

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    tap: Tap,
    connections: String,
    key_env: String,
    changes: watch::Sender<u64>,
}

impl Fixture {
    async fn new(label: &str, cap: usize, mode: TapMode) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("data.txt"), "base\n").expect("seed workspace");
        let TapWithUrl { tap, base_url } = start_tap(mode).await;
        let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
            .expect("store opens");
        let stamp = pet_kernel::time::now_epoch_millis();
        let connections = format!("conn:r3-{}-{}", std::process::id(), stamp);
        let key_env = pet_harness::provider_factory::credential_env_name(&connections);
        std::env::set_var(&key_env, "test-key-not-a-real-one");
        let document = json!({
            "connections": [{
                "connectionId": connections,
                "label": "r3 loopback",
                "protocol": "openai_chat",
                "baseUrl": base_url,
                "credentialRef": "provider/work",
                "models": [{"id": "work-model", "facts": {
                    "contextWindow": {"value": 32768, "source": "user"},
                    "maxOutputTokens": {"value": 4096, "source": "user"},
                    "toolCalling": {"state": "supported", "source": "user"}
                }}],
            }],
            "assistantModelRef": {"connectionId": connections, "modelId": "work-model"},
            "sessionModelRefs": {},
            "fishSchool": {"enabled": true, "roles": []},
        });
        let config = ConfigService::new(store.clone());
        let current = config
            .get(ConfigService::CONNECTIONS)
            .expect("read connections")
            .map(|row| row.revision);
        match config
            .patch(
                PatchRequest {
                    namespace: ConfigService::CONNECTIONS.to_string(),
                    expected_revision: current,
                    patch: document,
                    mutation_id: format!("mutation:r3-{stamp}"),
                },
                &LiveState::idle(),
            )
            .expect("connections patch")
        {
            PatchReply::Committed(_) => {}
            PatchReply::Conflict(_) => panic!("connections patch conflicted"),
        }
        let identity = parent_identity(TURN);
        store
            .record_turn_start(&identity, TURN, None)
            .expect("parent turn recorded");
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("parent provider is not used by role children"),
        ])));
        let mut loop_config = LoopConfig {
            provider_id: provider.script().provider_id.clone(),
            model_id: provider.script().model_id.clone(),
            mode: PermissionMode::Yolo,
            interactive: false,
            ui_available: false,
            max_output_tokens: Some(1024),
            system_prompt: format!(
                "The workspace root is {}. Tool paths may be absolute or relative to that root.",
                pet_kernel::paths::display_path(&workspace)
            ),
            ..LoopConfig::default()
        };
        loop_config.budget.max_model_requests = Some(8);
        loop_config.budget.max_wall_clock_ms = 60_000;
        loop_config.wall_clock_explicit = true;
        let tools: Arc<dyn Fn(&Path) -> pet_kernel::ports::ToolRegistry + Send + Sync> =
            Arc::new(|root: &Path| pet_tools::test_registry(root));
        let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
        *holder.lock().expect("parts") = Some(TaskRunnerParts {
            live_policy: None,
            store: store.clone(),
            provider,
            policy: PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1),
            loop_config,
            verifier: Arc::new(ProcessVerifier::new()),
            approvals: Arc::new(RefusingBroker),
            display: None,
            tools,
            context_memory: None,
            request_observer: None,
        });
        let runner = Arc::new(TurnChildRunner::new(Arc::clone(&holder)));
        let service = TaskService::new(
            TaskConfig::new(cap).with_cancel_drain_idle_ms(500),
            runner as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
        let (changes, _) = watch::channel(0u64);
        let change_seq = Arc::new(AtomicU64::new(0));
        let seq = Arc::clone(&change_seq);
        let tx = changes.clone();
        service.observe_changes(Arc::new(move || {
            let value = seq.fetch_add(1, Ordering::SeqCst) + 1;
            let _ = tx.send(value);
        }));
        // As production Harness::open wires it: the branch publication notifier is what turns
        // a durable task publication into a projection wake.
        service.set_published_notifier(Arc::new(|_event: &pet_kernel::event::EventEnvelope| {}));
        Fixture {
            root,
            workspace,
            store,
            service,
            tap,
            connections,
            key_env,
            changes,
        }
    }

    fn identity(&self) -> Identity {
        parent_identity(TURN)
    }

    fn scope(&self) -> ParentScope {
        ParentScope::turn(TURN, SESSION, &self.workspace, 32)
    }

    fn allow(&self, permits: usize) {
        self.tap.allow(permits);
    }

    fn allow_for(&self, needle: &str) {
        self.tap.allow_for(needle);
    }

    async fn wait_until(
        &self,
        timeout: Duration,
        label: &str,
        mut ready: impl FnMut(&Fixture) -> bool,
    ) {
        let mut rx = self.changes.subscribe();
        tokio::time::timeout(timeout, async {
            loop {
                if ready(self) {
                    return;
                }
                if rx.changed().await.is_err() {
                    return;
                }
            }
        })
        .await
        .unwrap_or_else(|_| panic!("timed out waiting for {label}"));
        if !ready(self) {
            panic!("timed out waiting for {label}");
        }
    }

    async fn yield_until(&self, label: &str, mut ready: impl FnMut(&Fixture) -> bool) {
        for _ in 0..200_000 {
            if ready(self) {
                return;
            }
            tokio::task::yield_now().await;
        }
        panic!("yield wait timed out for {label}");
    }

    async fn spawn_mode(
        &self,
        task: &str,
        mode: WorkspaceMode,
        detach: bool,
        budget: u64,
    ) -> SpawnReceipt {
        self.service
            .spawn(
                &self.scope(),
                SpawnRequest {
                    task: task.to_string(),
                    workspace_mode: mode,
                    allowed_paths: vec!["data.txt".to_string(), "child.txt".to_string()],
                    budget: TaskBudget::requests(budget),
                    deadline_ms: None,
                    role_id: None,
                    detach,
                    origin: Default::default(),
                },
            )
            .await
            .expect("child spawns")
    }

    fn child_phase(&self, task_id: &str) -> Option<ChildPhase> {
        self.service.child(task_id).map(|child| child.phase)
    }

    async fn wait_terminal(&self, task_id: &str) {
        self.wait_until(
            Duration::from_secs(15),
            &format!("{task_id} terminal"),
            |fixture| {
                fixture
                    .child_phase(task_id)
                    .is_some_and(ChildPhase::is_terminal)
            },
        )
        .await;
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = &self.connections;
        let _ = &self.key_env;
    }
}

struct SeamGuard {
    seam: Mutex<Option<failpoint::Seam>>,
}

impl SeamGuard {
    fn arm(name: &str) -> SeamGuard {
        SeamGuard {
            seam: Mutex::new(Some(failpoint::arm(name))),
        }
    }

    fn wait_hit(&self, timeout: Duration) -> bool {
        let guard = self.seam.lock().expect("seam guard");
        guard.as_ref().is_some_and(|seam| seam.wait_hit(timeout))
    }

    fn release(&self) {
        if let Some(seam) = self.seam.lock().expect("seam guard").take() {
            seam.release();
        }
    }
}

impl Drop for SeamGuard {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.seam.lock() {
            if let Some(seam) = guard.take() {
                seam.release();
            }
        }
    }
}

fn seam_name(stage: &str, task_id: &str, generation: u64) -> String {
    format!("tasks.admission.{stage}.{task_id}.gen{generation}")
}

fn request_contains(body: &Value, needle: &str) -> bool {
    body.to_string().contains(needle)
}

fn sanitize(task_id: &str) -> String {
    task_id.replace([':', '-', '.'], "_")
}

fn refuse_task_state(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_state_{} BEFORE UPDATE OF state ON task_children \
         WHEN NEW.task_id = '{}' \
         BEGIN SELECT RAISE(ABORT, 'settle refused for this test'); END;",
        sanitize(task_id),
        task_id
    ))
    .expect("trigger installed");
    raw
}

fn refuse_result_publish(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_publish_{} BEFORE UPDATE OF published_at ON events \
         WHEN OLD.published_at IS NULL AND NEW.published_at IS NOT NULL \
           AND json_extract(NEW.envelope, '$.payload.kind') = 'task_result' \
           AND json_extract(NEW.envelope, '$.payload.taskId') = '{}' \
         BEGIN SELECT RAISE(ABORT, 'result publish refused'); END;",
        sanitize(task_id),
        task_id
    ))
    .expect("trigger installed");
    raw
}

fn drop_trigger(raw: &rusqlite::Connection, name: &str) {
    raw.execute_batch(&format!("DROP TRIGGER {name}"))
        .expect("trigger removed");
}

// ---------------------------------------------------------------------------
// F1: an old-generation admission cannot start or damage generation two.
// ---------------------------------------------------------------------------

async fn run_stale_admission_order(label: &str, old_first: bool) {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(label, 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker instruction", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(blocker.status, "spawned");
    fixture.tap.wait_count(1).await;

    let child = fixture
        .spawn_mode(
            "generation one instruction",
            WorkspaceMode::IsolatedWrite,
            false,
            2,
        )
        .await;
    assert_eq!(child.status, "queued", "{child:?}");
    let task_id = child.task_id.clone();
    let gen1_seam = SeamGuard::arm(&seam_name("after_workspace_copy", &task_id, 1));
    // Let the blocker settle, which frees the slot and lets the queued generation one admit.
    fixture.allow_for("blocker instruction");
    assert!(
        gen1_seam.wait_hit(Duration::from_secs(10)),
        "generation one admission paused after workspace copy"
    );
    let gen1_workspace = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert!(
        gen1_workspace.join("data.txt").is_file(),
        "gen1 copy exists"
    );
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(
        ledger.child_reserved(&task_id),
        2,
        "gen1 reservation: {ledger:?}"
    );

    // Cancel while generation one is still admitting: it must settle generation one without
    // waiting for the paused admission thread.
    let cancelled = fixture
        .service
        .cancel_child(TURN, SESSION, &task_id, "user_stop")
        .await
        .expect("cancel accepted");
    assert!(cancelled.accepted && cancelled.settled, "{cancelled:?}");
    assert_eq!(cancelled.phase, "settled", "{cancelled:?}");
    assert!(cancelled.quiescent && !cancelled.pending, "{cancelled:?}");
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(
        ledger.child_reserved(&task_id),
        0,
        "gen1 reservation returned before gen2: {ledger:?}"
    );
    assert_eq!(
        fixture.store.task_generation(&task_id).expect("gen"),
        Some(1)
    );

    // Resume advances to generation two in the same task slot and pauses before launch.
    let gen2_seam = SeamGuard::arm(&seam_name("before_launch", &task_id, 2));
    let resume_service = Arc::clone(&fixture.service);
    let resume_id = task_id.clone();
    let resume_task = tokio::spawn(async move {
        resume_service
            .resume_child(TURN, SESSION, &resume_id, "generation two instruction")
            .await
    });
    assert!(
        gen2_seam.wait_hit(Duration::from_secs(10)),
        "generation two admission paused before launch"
    );
    let gen2_workspace = fixture
        .root
        .join("tasks")
        .join(task_id.replace(':', "_"))
        .join("workspace-g2");
    assert!(
        gen2_workspace.join("data.txt").is_file(),
        "gen2 has its own isolated workspace ({})",
        gen2_workspace.display()
    );
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(
        ledger.child_reserved(&task_id),
        1,
        "gen2 reservation belongs to gen2 (queued gen1 reserved nothing): {ledger:?}"
    );
    assert_eq!(
        fixture.store.task_generation(&task_id).expect("gen"),
        Some(2)
    );

    let finish_new = || async {
        gen2_seam.release();
        let receipt = resume_task
            .await
            .expect("resume joins")
            .expect("generation two resumes");
        assert_eq!(receipt.status, "running", "{receipt:?}");
        fixture.tap.wait_count(2).await;
        fixture.allow_for("generation two instruction");
        fixture.wait_terminal(&task_id).await;
    };
    if old_first {
        gen1_seam.release();
        fixture
            .yield_until("gen1 workspace cleaned", |_| !gen1_workspace.exists())
            .await;
        assert!(
            gen2_workspace.join("data.txt").is_file(),
            "the stale admission's cleanup must not delete gen2's workspace"
        );
        finish_new().await;
    } else {
        finish_new().await;
        assert!(
            gen2_workspace.join("data.txt").is_file(),
            "gen2 workspace intact after running"
        );
        gen1_seam.release();
        fixture
            .yield_until("gen1 workspace cleaned", |_| !gen1_workspace.exists())
            .await;
        assert!(
            gen2_workspace.join("data.txt").is_file(),
            "the late stale cleanup must not delete the completed gen2 workspace"
        );
    }

    let requests = fixture.tap.requests();
    let gen1_requests = requests
        .iter()
        .filter(|body| request_contains(body, "generation one instruction"))
        .count();
    let gen2_requests = requests
        .iter()
        .filter(|body| request_contains(body, "generation two instruction"))
        .count();
    assert_eq!(gen1_requests, 0, "old payload never reached the model");
    assert_eq!(gen2_requests, 1, "new instruction ran exactly once");
    let child_state = fixture.service.child(&task_id).expect("child");
    let result = child_state.result.expect("gen2 result");
    assert_eq!(result.kind, ResultKind::Committed);
    assert_eq!(result.result_revision, 2, "{result:?}");
    assert_eq!(
        fixture.store.task_generation(&task_id).expect("gen"),
        Some(2)
    );
    let results = fixture.store.task_results(TURN).expect("result rows");
    assert_eq!(
        results
            .iter()
            .filter(|row| row.task_id == task_id && row.result_revision == 2)
            .count(),
        1,
        "gen2 result owned at revision 2: {results:?}"
    );
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(ledger.child_spent(&task_id), 1, "{ledger:?}");
    assert_eq!(ledger.child_reserved(&task_id), 0, "{ledger:?}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f1_old_generation_admission_finishing_first_cannot_start_generation_two() {
    run_stale_admission_order("f1-old-first", true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f1_new_generation_finishing_first_survives_the_stale_admission_cleanup() {
    run_stale_admission_order("f1-new-first", false).await;
}

// ---------------------------------------------------------------------------
// F2: running + admitting decide capacity, cap 1 and 2.
// ---------------------------------------------------------------------------

async fn run_settlement_spawn_cap(label: &str, cap: usize) {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(label, cap, TapMode::Text).await;
    let mut running = Vec::new();
    for index in 0..cap {
        let receipt = fixture
            .spawn_mode(
                &format!("runner {index}"),
                WorkspaceMode::ReadOnly,
                false,
                2,
            )
            .await;
        assert_eq!(receipt.status, "spawned", "{receipt:?}");
        running.push(receipt.task_id);
    }
    fixture.tap.wait_count(cap).await;
    assert_eq!(fixture.tap.peak(), cap, "cap runner group reached {cap}");
    let queued = fixture
        .spawn_mode("queued B", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(queued.status, "queued", "{queued:?}");
    let queued_id = queued.task_id.clone();
    let seam = SeamGuard::arm(&seam_name("after_workspace_copy", &queued_id, 1));
    // Settle one running child so B's admission begins, then try to spawn C while B admits.
    fixture.allow_for("runner 0");
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "B admission paused after workspace copy"
    );
    let spawned = fixture
        .spawn_mode("spawn C", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(
        spawned.status, "queued",
        "admitting B already occupies a slot, so C must queue: {spawned:?}"
    );
    let spawned_id = spawned.task_id.clone();
    assert_eq!(
        fixture.tap.count(),
        cap,
        "C must not have reached the model"
    );
    seam.release();
    // B reaches the model while C waits; release B then C.
    fixture.tap.wait_count(cap + 1).await;
    assert_eq!(
        fixture.tap.peak(),
        cap,
        "peak must stay at cap while B runs"
    );
    fixture.allow_for("queued B");
    fixture.tap.wait_count(cap + 2).await;
    fixture.allow_for("spawn C");
    fixture.wait_terminal(&queued_id).await;
    fixture.wait_terminal(&spawned_id).await;
    if let Some(remaining) = running.get(1) {
        fixture.allow_for("runner 1");
        fixture.wait_terminal(remaining).await;
    }
    assert!(
        fixture.tap.peak() <= cap,
        "peak {} exceeded cap {cap}",
        fixture.tap.peak()
    );
    let requests = fixture.tap.requests();
    let b_at = requests
        .iter()
        .position(|body| request_contains(body, "queued B"))
        .expect("B request");
    let c_at = requests
        .iter()
        .position(|body| request_contains(body, "spawn C"))
        .expect("C request");
    assert!(b_at < c_at, "FIFO: queued B precedes later spawn C");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f2_cap1_settlement_spawn_peak_respects_admitting_slot() {
    run_settlement_spawn_cap("f2-spawn-cap1", 1).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f2_cap2_settlement_spawn_peak_respects_admitting_slot() {
    run_settlement_spawn_cap("f2-spawn-cap2", 2).await;
}

async fn run_settlement_resume_cap(label: &str, cap: usize) {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(label, cap, TapMode::Text).await;
    let resumed = fixture
        .spawn_mode("resumable R", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    fixture.allow_for("resumable R");
    fixture.wait_terminal(&resumed.task_id).await;
    let mut running = Vec::new();
    for index in 0..cap {
        let receipt = fixture
            .spawn_mode(&format!("live {index}"), WorkspaceMode::ReadOnly, false, 2)
            .await;
        assert_eq!(receipt.status, "spawned", "{receipt:?}");
        running.push(receipt.task_id);
    }
    fixture.tap.wait_count(1 + cap).await;
    let resumed_receipt = fixture
        .service
        .resume_child(TURN, SESSION, &resumed.task_id, "R generation two")
        .await
        .expect("queued resume accepted");
    assert_eq!(resumed_receipt.status, "queued", "{resumed_receipt:?}");
    let seam = SeamGuard::arm(&seam_name("after_workspace_copy", &resumed.task_id, 2));
    fixture.allow_for("live 0");
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "resumed admission paused after workspace copy"
    );
    let spawned = fixture
        .spawn_mode("spawn after resume", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(
        spawned.status, "queued",
        "admitting resume occupies a slot; new spawn must queue: {spawned:?}"
    );
    assert_eq!(
        fixture.tap.count(),
        1 + cap,
        "spawn must not reach the model"
    );
    seam.release();
    fixture.tap.wait_count(2 + cap).await;
    assert!(
        fixture.tap.peak() <= cap,
        "peak {} > cap {cap}",
        fixture.tap.peak()
    );
    fixture.allow_for("R generation two");
    fixture.tap.wait_count(3 + cap).await;
    fixture.allow_for("spawn after resume");
    fixture.wait_terminal(&resumed.task_id).await;
    fixture.wait_terminal(&spawned.task_id).await;
    if let Some(remaining) = running.get(1) {
        fixture.allow_for("live 1");
        fixture.wait_terminal(remaining).await;
    }
    assert!(
        fixture.tap.peak() <= cap,
        "peak {} exceeded cap {cap}",
        fixture.tap.peak()
    );
    let requests = fixture.tap.requests();
    let resume_at = requests
        .iter()
        .position(|body| request_contains(body, "R generation two"))
        .expect("resumed request");
    let spawn_at = requests
        .iter()
        .position(|body| request_contains(body, "spawn after resume"))
        .expect("spawn request");
    assert!(
        resume_at < spawn_at,
        "FIFO: queued resume precedes later spawn"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f2_cap1_settlement_resume_peak_respects_admitting_slot() {
    run_settlement_resume_cap("f2-resume-cap1", 1).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f2_cap2_settlement_resume_peak_respects_admitting_slot() {
    run_settlement_resume_cap("f2-resume-cap2", 2).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f2_cap2_two_concurrent_settlements_cannot_over_admit() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f2-two-settle", 2, TapMode::Text).await;
    let a = fixture
        .spawn_mode("A cap2", WorkspaceMode::ReadOnly, false, 2)
        .await;
    let b = fixture
        .spawn_mode("B cap2", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(2).await;
    assert_eq!(fixture.tap.peak(), 2);
    let c = fixture
        .spawn_mode("C cap2", WorkspaceMode::ReadOnly, false, 2)
        .await;
    let d = fixture
        .spawn_mode("D cap2", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(c.status, "queued", "{c:?}");
    assert_eq!(d.status, "queued", "{d:?}");
    let c_seam = SeamGuard::arm(&seam_name("after_workspace_copy", &c.task_id, 1));
    let d_seam = SeamGuard::arm(&seam_name("after_workspace_copy", &d.task_id, 1));
    fixture.allow_for("A cap2");
    fixture.allow_for("B cap2");
    assert!(
        c_seam.wait_hit(Duration::from_secs(10)),
        "C admission paused"
    );
    assert!(
        d_seam.wait_hit(Duration::from_secs(10)),
        "D admission paused"
    );
    let e = fixture
        .spawn_mode("E cap2", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(
        e.status, "queued",
        "two admitting slots fill cap 2, so E must queue: {e:?}"
    );
    assert_eq!(fixture.tap.count(), 2);
    c_seam.release();
    fixture.tap.wait_count(3).await;
    d_seam.release();
    fixture.tap.wait_count(4).await;
    assert!(fixture.tap.peak() <= 2, "peak {} > 2", fixture.tap.peak());
    fixture.allow_for("C cap2");
    fixture.tap.wait_count(5).await;
    assert!(fixture.tap.peak() <= 2, "peak {} > 2", fixture.tap.peak());
    fixture.allow_for("D cap2");
    fixture.allow_for("E cap2");
    fixture.wait_terminal(&c.task_id).await;
    fixture.wait_terminal(&d.task_id).await;
    fixture.wait_terminal(&e.task_id).await;
    fixture.wait_terminal(&a.task_id).await;
    fixture.wait_terminal(&b.task_id).await;
    assert!(
        fixture.tap.peak() <= 2,
        "peak {} exceeded cap 2",
        fixture.tap.peak()
    );
    let requests = fixture.tap.requests();
    let position = |needle: &str| {
        requests
            .iter()
            .position(|body| request_contains(body, needle))
            .unwrap_or_else(|| panic!("missing {needle}"))
    };
    assert!(position("C cap2") < position("D cap2"));
    assert!(position("D cap2") < position("E cap2"));
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// F3: queued cancel honesty: lost race goes to running cancel; refusals stay pending.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f3_queued_cancel_losing_the_running_race_takes_the_real_cancel_path() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f3-lost-race", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode("queued cancel race", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(child.status, "queued");
    let cancel_seam = SeamGuard::arm("tasks.cancel.after_child_read");
    let service = Arc::clone(&fixture.service);
    let task_id = child.task_id.clone();
    let cancel_task = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &task_id, "user_stop")
            .await
    });
    assert!(
        cancel_seam.wait_hit(Duration::from_secs(10)),
        "cancel read the queued phase and paused"
    );
    // Let the blocker settle: the queued child is admitted and starts a real model request.
    fixture.allow_for("blocker");
    fixture.tap.wait_count(2).await;
    assert_eq!(
        fixture.child_phase(&child.task_id),
        Some(ChildPhase::Running)
    );
    cancel_seam.release();
    // Let the held model request finish so the cancelled turn can settle.
    fixture.allow_for("queued cancel race");
    let outcome = tokio::time::timeout(Duration::from_secs(10), cancel_task)
        .await
        .expect("cancel finishes")
        .expect("cancel task joins")
        .expect("cancel accepted");
    assert!(outcome.accepted, "{outcome:?}");
    assert!(
        outcome.cancel_requested,
        "the running token was cancelled: {outcome:?}"
    );
    assert_eq!(outcome.phase_before, "queued", "{outcome:?}");
    let terminal = outcome.phase == "settled" || outcome.phase == "unknown";
    assert_eq!(
        outcome.settled, terminal,
        "settled must state the real terminal phase, never a fake one: {outcome:?}"
    );
    assert_eq!(
        outcome.quiescent,
        terminal && !outcome.pending,
        "{outcome:?}"
    );
    fixture.wait_terminal(&child.task_id).await;
    let result = fixture
        .service
        .child(&child.task_id)
        .and_then(|child| child.result)
        .expect("cancel result");
    assert_eq!(result.kind, ResultKind::Cancelled, "{result:?}");
    let _ = blocker;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f3_queued_cancel_store_write_refusal_reports_pending_then_retries() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f3-write-refusal", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode("queued write refused", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(child.status, "queued");
    let raw = refuse_task_state(&fixture.root, &child.task_id);
    let outcome = fixture
        .service
        .cancel_child(TURN, SESSION, &child.task_id, "user_stop")
        .await
        .expect("cancel accepted");
    assert!(outcome.accepted && outcome.cancel_requested, "{outcome:?}");
    assert!(
        !outcome.settled,
        "the write was refused: must not claim settled: {outcome:?}"
    );
    assert!(!outcome.quiescent && outcome.pending, "{outcome:?}");
    assert_eq!(outcome.phase, "queued", "{outcome:?}");
    assert!(outcome.note.contains("quiescence_pending"), "{outcome:?}");
    let row = fixture
        .store
        .task_children(TURN)
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == child.task_id)
        .expect("child row");
    assert_eq!(
        row.state, "queued",
        "durable row is still queued while refused"
    );
    let resumed = fixture
        .service
        .resume_child(
            TURN,
            SESSION,
            &child.task_id,
            "should be refused while pending",
        )
        .await;
    assert!(
        resumed.is_err(),
        "a pending queued settlement is not resumable: {resumed:?}"
    );
    drop_trigger(&raw, &format!("refuse_state_{}", sanitize(&child.task_id)));
    fixture.wait_terminal(&child.task_id).await;
    let result = fixture
        .service
        .child(&child.task_id)
        .and_then(|child| child.result)
        .expect("retried result");
    assert_eq!(result.kind, ResultKind::Cancelled);
    assert_eq!(result.result_revision, 1);
    let results = fixture.store.task_results(TURN).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|row| row.task_id == child.task_id)
            .count(),
        1,
        "one frozen settlement writes one result: {results:?}"
    );
    let rows = fixture.store.task_children(TURN).expect("rows");
    assert_eq!(
        rows.into_iter()
            .find(|row| row.task_id == child.task_id)
            .expect("row")
            .state,
        "settled"
    );
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(ledger.child_reserved(&child.task_id), 0, "{ledger:?}");
    assert_eq!(ledger.child_spent(&child.task_id), 0, "{ledger:?}");
    let _ = blocker;
    fixture.allow(1);
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f3_queued_cancel_publish_refusal_is_pending_until_republished_once() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f3-publish-refusal", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode("queued publish refused", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(child.status, "queued");
    let raw = refuse_result_publish(&fixture.root, &child.task_id);
    let outcome = fixture
        .service
        .cancel_child(TURN, SESSION, &child.task_id, "user_stop")
        .await
        .expect("cancel accepted");
    assert!(outcome.accepted && outcome.cancel_requested, "{outcome:?}");
    assert!(
        !outcome.settled,
        "publish was refused: must not claim settled: {outcome:?}"
    );
    assert!(!outcome.quiescent && outcome.pending, "{outcome:?}");
    assert_eq!(outcome.phase, "queued", "{outcome:?}");
    let row = fixture
        .store
        .task_children(TURN)
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == child.task_id)
        .expect("row");
    assert_eq!(
        row.state,
        pet_store::tasks::PENDING_PUBLICATION_STATE,
        "committed-but-unpublished row projects pending_publication"
    );
    // While refused, the result is not visible and retry cannot publish yet.
    assert!(fixture
        .store
        .task_result_in_scope(SESSION, BRANCH, &child.task_id, 1)
        .expect("visible read")
        .is_none());
    drop_trigger(
        &raw,
        &format!("refuse_publish_{}", sanitize(&child.task_id)),
    );
    fixture.wait_terminal(&child.task_id).await;
    let result = fixture
        .service
        .child(&child.task_id)
        .and_then(|child| child.result)
        .expect("result after republish");
    assert_eq!(result.kind, ResultKind::Cancelled);
    assert_eq!(result.result_revision, 1);
    let visible = fixture
        .store
        .task_result_in_scope(SESSION, BRANCH, &child.task_id, 1)
        .expect("visible read");
    assert!(visible.is_some(), "republished result is visible");
    let results = fixture.store.task_results(TURN).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|row| row.task_id == child.task_id)
            .count(),
        1,
        "republish does not duplicate the result row: {results:?}"
    );
    let events = fixture
        .store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.payload.get("kind").and_then(Value::as_str) == Some("task_result")
                && event.payload.get("taskId").and_then(Value::as_str)
                    == Some(child.task_id.as_str())
        })
        .count();
    assert_eq!(events, 1, "one result lane event for the cancelled run");
    let ledger = fixture.service.ledger(TURN).expect("ledger");
    assert_eq!(ledger.child_reserved(&child.task_id), 0, "{ledger:?}");
    assert_eq!(ledger.child_spent(&child.task_id), 0, "{ledger:?}");
    let _ = blocker;
    fixture.allow(1);
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f3_queued_cancel_recovers_committed_lane_and_republishes_once() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f3-republish-once", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode("queued republish once", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(child.status, "queued");
    let raw = refuse_result_publish(&fixture.root, &child.task_id);
    let seam = SeamGuard::arm("tasks.settlement.after_committed_record_found");
    let service = Arc::clone(&fixture.service);
    let task_id = child.task_id.clone();
    let cancel_task = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &task_id, "user_stop")
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "committed settlement paused before its republish"
    );
    let row = fixture
        .store
        .task_children(TURN)
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == child.task_id)
        .expect("row");
    assert_eq!(row.state, pet_store::tasks::PENDING_PUBLICATION_STATE);
    drop_trigger(
        &raw,
        &format!("refuse_publish_{}", sanitize(&child.task_id)),
    );
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), cancel_task)
        .await
        .expect("cancel joins")
        .expect("cancel task joins")
        .expect("cancel accepted");
    assert!(outcome.accepted, "{outcome:?}");
    assert!(
        outcome.settled && outcome.quiescent && !outcome.pending,
        "{outcome:?}"
    );
    assert_eq!(outcome.phase, "settled", "{outcome:?}");
    let results = fixture.store.task_results(TURN).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|row| row.task_id == child.task_id)
            .count(),
        1,
        "republish after commit writes once: {results:?}"
    );
    let events = fixture
        .store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.payload.get("kind").and_then(Value::as_str) == Some("task_result")
                && event.payload.get("taskId").and_then(Value::as_str)
                    == Some(child.task_id.as_str())
        })
        .count();
    assert_eq!(events, 1);
    let _ = blocker;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// F4: merge readiness is same-generation; resume cannot slip behind Ready(None).
// ---------------------------------------------------------------------------

async fn run_merge_readiness_generation(label: &str, mode: WorkspaceMode, queued: bool) {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(label, 1, TapMode::Text).await;
    let gen1 = fixture.spawn_mode("generation one", mode, false, 4).await;
    fixture.tap.wait_count(1).await;
    fixture.allow_for("generation one");
    fixture.wait_terminal(&gen1.task_id).await;
    let first_result = fixture
        .service
        .child(&gen1.task_id)
        .and_then(|child| child.result)
        .expect("gen1 result");
    assert_eq!(first_result.kind, ResultKind::Committed, "{first_result:?}");
    assert_eq!(first_result.result_revision, 1);
    // Adopted by the parent's answer.
    fixture
        .store
        .task_mark_context_accepted(&gen1.task_id, 1, &pet_kernel::time::now_rfc3339_millis())
        .expect("mark adopted");
    // For the queued case a detached blocker occupies the only slot, so a resume must wait;
    // detached children never hold the delivery join, so readiness is still reachable.
    let blocker = if queued {
        let blocker = fixture
            .spawn_mode("detached blocker", WorkspaceMode::ReadOnly, true, 2)
            .await;
        assert_eq!(blocker.status, "spawned", "{blocker:?}");
        fixture.tap.wait_count(2).await;
        Some(blocker.task_id)
    } else {
        None
    };

    let requests_before = fixture.tap.count();
    let seam = SeamGuard::arm("tasks.merge_readiness.after_durable_rows");
    let service = Arc::clone(&fixture.service);
    let identity = fixture.identity();
    let readiness_task = tokio::spawn(async move { service.merge_readiness(&identity) });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "merge readiness paused after reading durable rows"
    );
    let resumed = fixture
        .service
        .resume_child(TURN, SESSION, &gen1.task_id, "generation two")
        .await
        .expect("resume accepted during the readiness window");
    if queued {
        assert_eq!(resumed.status, "queued", "{resumed:?}");
        assert_eq!(
            fixture.tap.count(),
            requests_before,
            "queued gen2 made no request"
        );
    } else {
        assert_eq!(resumed.status, "running", "{resumed:?}");
        fixture.tap.wait_count(requests_before + 1).await;
        assert_eq!(
            fixture.child_phase(&gen1.task_id),
            Some(ChildPhase::Running)
        );
    }
    seam.release();
    let readiness = tokio::time::timeout(Duration::from_secs(10), readiness_task)
        .await
        .expect("readiness joins")
        .expect("readiness task joins")
        .expect("readiness result");
    match readiness {
        MergeReadiness::Pending { running } => {
            assert!(
                running.contains(&gen1.task_id),
                "generation two must be joined, not skipped by gen1's durable row: {running:?}"
            );
        }
        other => panic!("expected Pending for generation two, got {other:?}"),
    }
    assert!(
        fixture
            .child_phase(&gen1.task_id)
            .is_some_and(|phase| !phase.is_terminal()),
        "the new generation is still live"
    );
    // Drain the new run (and detached blocker) so nothing outlives the fixture.
    fixture.allow(8);
    if let Some(blocker) = blocker {
        fixture.wait_terminal(&blocker).await;
    }
    fixture.wait_terminal(&gen1.task_id).await;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_read_only_queued_generation_is_not_skipped_by_merge_readiness() {
    run_merge_readiness_generation("f4-ro-queued", WorkspaceMode::ReadOnly, true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_read_only_running_generation_is_not_skipped_by_merge_readiness() {
    run_merge_readiness_generation("f4-ro-running", WorkspaceMode::ReadOnly, false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_isolated_write_queued_generation_is_not_skipped_by_merge_readiness() {
    run_merge_readiness_generation("f4-iw-queued", WorkspaceMode::IsolatedWrite, true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_isolated_write_running_generation_is_not_skipped_by_merge_readiness() {
    run_merge_readiness_generation("f4-iw-running", WorkspaceMode::IsolatedWrite, false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_delivery_snapshot_closes_ordinary_resume_entry() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("f4-sealed", 1, TapMode::Text).await;
    let gen1 = fixture
        .spawn_mode("generation one ready", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    fixture.allow_for("generation one ready");
    fixture.wait_terminal(&gen1.task_id).await;
    let readiness = fixture
        .service
        .merge_readiness(&fixture.identity())
        .expect("readiness");
    assert!(
        matches!(readiness, MergeReadiness::Ready(None)),
        "read_only gen1 has no merge input: {readiness:?}"
    );
    let refused = fixture
        .service
        .resume_child(
            TURN,
            SESSION,
            &gen1.task_id,
            "generation two after delivery snapshot",
        )
        .await
        .expect_err("resume after Ready(None) must be refused");
    match refused {
        TaskError::NotResumable { reason, .. } => {
            assert!(reason.contains("delivery"), "{reason}");
        }
        other => panic!("unexpected refusal: {other:?}"),
    }
    assert_eq!(fixture.tap.count(), 1, "refused resume made no request");
    assert_eq!(
        fixture.store.task_generation(&gen1.task_id).expect("gen"),
        Some(1)
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// V3: the publication that makes a result visible wakes the original waiter; the
// in-memory tail keeps its own notification.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn v3_real_publication_wakes_the_original_waiter_before_memory_tail() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("v3-wake", 1, TapMode::Text).await;
    let child = fixture
        .spawn_mode("wake target", WorkspaceMode::ReadOnly, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    let background = Arc::new(BackgroundProcesses::new());
    let inputs = Arc::new(AsyncInputs::new(
        fixture.store.clone(),
        Arc::clone(&fixture.service),
        background,
    ));
    let identity = fixture.identity();

    // The synchronous settlement seam can strand a spawned waiter in the publishing
    // worker's local slot. Observe the original future's wake directly instead.
    use std::task::{Context, Wake, Waker};
    struct PublicationWake(std::sync::atomic::AtomicBool);
    impl Wake for PublicationWake {
        fn wake(self: Arc<Self>) {
            self.0.store(true, Ordering::SeqCst);
        }
    }
    let signal = Arc::new(PublicationWake(Default::default()));
    let waker = Waker::from(signal.clone());
    let mut cx = Context::from_waker(&waker);
    let mut waiter = inputs.wait(
        &identity,
        AsyncWaitSelector::Any,
        Duration::from_secs(10),
        CancelToken::new(),
    );
    assert!(waiter.as_mut().poll(&mut cx).is_pending());
    assert!(!signal.0.load(Ordering::SeqCst));

    let notices = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&notices);
    fixture.service.observe_changes(Arc::new(move || {
        counter.fetch_add(1, Ordering::SeqCst);
    }));
    let memory_seam = SeamGuard::arm("tasks.settlement.after_memory_update");
    let store_seam = SeamGuard::arm("tasks.settlement.after_store_publish");
    fixture.allow_for("wake target");
    assert!(
        store_seam.wait_hit(Duration::from_secs(10)),
        "settlement paused after durable publication, before memory tail"
    );
    let visible = fixture
        .store
        .task_result_in_scope(SESSION, BRANCH, &child.task_id, 1)
        .expect("visible read");
    assert!(
        visible.is_some(),
        "durable publication made the result visible"
    );
    let notices_at_publication = notices.load(Ordering::SeqCst);
    assert!(
        notices_at_publication > 0,
        "the publication itself woke projection observers"
    );
    assert!(
        signal.0.load(Ordering::SeqCst),
        "publication woke the waiter"
    );
    let std::task::Poll::Ready(readiness) = waiter.as_mut().poll(&mut cx) else {
        panic!("the original waiter still pending at durable publication");
    };
    match readiness {
        AsyncWaitReadiness::Item(item) => assert_eq!(item.task_id, child.task_id),
        other => panic!("expected the published result, got {other:?}"),
    }
    let scope = pet_kernel::ports::ChildTurnScope {
        session_id: identity.session_id.clone(),
        branch_id: identity.branch_id.clone(),
        turn_id: identity.turn_id.clone().expect("parent turn"),
    };
    let adoption = inputs.pending(&scope).expect("published receipt");
    assert_eq!(adoption.refs, [format!("{}@1", child.task_id)]);
    inputs.accepted(&scope, &adoption.refs);
    assert!(inputs.pending(&scope).is_none());
    store_seam.release();
    assert!(
        memory_seam.wait_hit(Duration::from_secs(10)),
        "settlement reached the in-memory tail seam"
    );
    assert!(
        notices.load(Ordering::SeqCst) > notices_at_publication,
        "the in-memory tail keeps its own notification"
    );
    memory_seam.release();
    fixture.wait_terminal(&child.task_id).await;
    assert!(
        inputs.pending(&scope).is_none(),
        "memory tail redelivered result"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// N1-N4 (round 4): generation ownership at settlement, FIFO against a direct spawn, honest
// process observation, and a delivery seal that belongs to one candidate.
// ---------------------------------------------------------------------------

/// The name the service arms for one settlement window of one run.
fn settlement_seam(stage: &str, task_id: &str, generation: u64) -> String {
    format!("tasks.settlement.{stage}.{task_id}.gen{generation}")
}

/// A store trigger that refuses the queued -> running move for one child, so its admission fails
/// at the hand-over instead of starting the run.
fn refuse_running_state(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_running_{} BEFORE UPDATE OF state ON task_children \
         WHEN NEW.task_id = '{}' AND NEW.state = 'running' \
         BEGIN SELECT RAISE(ABORT, 'running state refused for this test'); END;",
        sanitize(task_id),
        task_id
    ))
    .expect("trigger installed");
    raw
}

/// Publishes one more answer for the parent turn — what the loop writes when a verification
/// finding is handed back to the model for another round.
fn publish_parent_answer(fixture: &Fixture, label: &str) {
    let identity = fixture.identity();
    let written = fixture
        .store
        .append_events(vec![pet_store::NewEvent::new(
            format!("event:{label}"),
            pet_kernel::event::Category::ModelMessage,
            &identity,
            json!({
                "requestId": format!("request:{label}"),
                "providerId": "loopback",
                "modelId": "work-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "the finding was handed back"}],
            }),
        )])
        .expect("the rework answer is recorded");
    let through = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .store
        .publish_through(&identity.session_id, &identity.branch_id, through)
        .expect("the rework answer is published");
}

/// A registered process that never proves it stopped.
struct StubbornProcess {
    label: &'static str,
}

impl StubbornProcess {
    fn new(label: &'static str) -> StubbornProcess {
        StubbornProcess { label }
    }
}

impl RegisteredProcess for StubbornProcess {
    fn terminate(&self) -> bool {
        false
    }

    fn stopped(&self) -> bool {
        false
    }

    fn describe(&self) -> String {
        self.label.to_string()
    }
}

/// A registered process that is still running when the stop first asks, and has exited by the
/// time the drain ends: the shape a first probe must not freeze into the answer.
struct LateStopProcess {
    label: &'static str,
    terminated: (std::sync::Mutex<bool>, std::sync::Condvar),
    stopped: std::sync::atomic::AtomicBool,
}

impl LateStopProcess {
    fn new(label: &'static str) -> LateStopProcess {
        LateStopProcess {
            label,
            terminated: (std::sync::Mutex::new(false), std::sync::Condvar::new()),
            stopped: std::sync::atomic::AtomicBool::new(false),
        }
    }

    /// Blocks until the stop has asked this process to terminate.
    fn wait_terminate(&self, timeout: Duration) -> bool {
        let deadline = std::time::Instant::now() + timeout;
        let (lock, signal) = &self.terminated;
        let mut done = lock.lock().expect("terminated flag");
        while !*done {
            let left = deadline.saturating_duration_since(std::time::Instant::now());
            if left.is_zero() {
                return false;
            }
            let waited = signal.wait_timeout(done, left).expect("terminated wait");
            done = waited.0;
            if waited.1.timed_out() && !*done {
                return false;
            }
        }
        true
    }

    fn mark_stopped(&self) {
        self.stopped.store(true, Ordering::SeqCst);
    }
}

impl RegisteredProcess for LateStopProcess {
    fn terminate(&self) -> bool {
        let (lock, signal) = &self.terminated;
        *lock.lock().expect("terminated flag") = true;
        signal.notify_all();
        false
    }

    fn stopped(&self) -> bool {
        self.stopped.load(Ordering::SeqCst)
    }

    fn describe(&self) -> String {
        self.label.to_string()
    }
}

/// A registered process that never proves it stopped, and records how often a stop asked it to.
struct CountingStubbornProcess {
    label: &'static str,
    terminated: (Mutex<usize>, std::sync::Condvar),
}

impl CountingStubbornProcess {
    fn new(label: &'static str) -> CountingStubbornProcess {
        CountingStubbornProcess {
            label,
            terminated: (Mutex::new(0), std::sync::Condvar::new()),
        }
    }

    fn wait_terminate(&self, timeout: Duration) -> bool {
        let deadline = std::time::Instant::now() + timeout;
        let (lock, signal) = &self.terminated;
        let mut count = lock.lock().expect("terminated count");
        while *count == 0 {
            let left = deadline.saturating_duration_since(std::time::Instant::now());
            if left.is_zero() {
                return false;
            }
            let waited = signal.wait_timeout(count, left).expect("terminated wait");
            count = waited.0;
            if waited.1.timed_out() && *count == 0 {
                return false;
            }
        }
        true
    }

    fn terminate_count(&self) -> usize {
        *self.terminated.0.lock().expect("terminated count")
    }
}

impl RegisteredProcess for CountingStubbornProcess {
    fn terminate(&self) -> bool {
        let (lock, signal) = &self.terminated;
        *lock.lock().expect("terminated count") += 1;
        signal.notify_all();
        false
    }

    fn stopped(&self) -> bool {
        false
    }

    fn describe(&self) -> String {
        self.label.to_string()
    }
}

/// N4: the seal belongs to **one** delivery candidate, not to the turn.
///
/// A verification follow-up (or a review that sends the draft back) is the turn answering again
/// after the candidate was formed. That answer is the decision to rework, so the resume the
/// model makes from it must be admitted — and the frozen merge the abandoned candidate carried
/// must stop being committable.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn f4_rework_answer_releases_the_seal_and_retires_the_old_proposal() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("n4-rework", 1, TapMode::Text).await;
    let gen1 = fixture
        .spawn_mode("writable gen one", WorkspaceMode::IsolatedWrite, false, 2)
        .await;
    fixture.tap.wait_count(1).await;
    fixture.allow_for("writable gen one");
    fixture.wait_terminal(&gen1.task_id).await;
    fixture
        .store
        .task_mark_context_accepted(&gen1.task_id, 1, &pet_kernel::time::now_rfc3339_millis())
        .expect("mark adopted");
    let readiness = fixture
        .service
        .merge_readiness(&fixture.identity())
        .expect("readiness");
    let MergeReadiness::Ready(Some(proposal)) = readiness else {
        panic!("an isolated-write result must produce a merge candidate: {readiness:?}");
    };
    let retired = fixture
        .service
        .merge_proposal(&fixture.identity(), &proposal.digest)
        .expect("the proposal is committable while the candidate stands");
    assert_eq!(retired.digest, proposal.digest);
    // While the candidate is the turn's current intent, the seal holds.
    let refused = fixture
        .service
        .resume_child(TURN, SESSION, &gen1.task_id, "rework after verification")
        .await
        .expect_err("a resume behind an un-abandoned candidate is refused");
    assert!(
        matches!(refused, TaskError::NotResumable { .. }),
        "{refused:?}"
    );
    // The turn answers again: the verification finding was handed back to the model.
    publish_parent_answer(&fixture, "answer-rework");
    let resumed = fixture
        .service
        .resume_child(
            TURN,
            SESSION,
            &gen1.task_id,
            "fix what verification rejected",
        )
        .await
        .expect("the rework answer releases the seal");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    fixture.tap.wait_count(2).await;
    // The abandoned candidate's plan can no longer be committed: the resumed run owns a newer
    // generation, so a rebuilt plan either does not exist or answers to a different digest.
    let stale = fixture
        .service
        .recheck_merge(&fixture.identity(), &proposal.digest);
    assert!(
        stale.is_err(),
        "the retired proposal must not recheck: {stale:?}"
    );
    let commit = fixture
        .service
        .commit_merge(&fixture.identity(), &proposal.digest);
    assert_ne!(
        commit.outcome,
        pet_kernel::Outcome::Succeeded,
        "the retired proposal must not commit: {commit:?}"
    );
    fixture.allow_for("fix what verification rejected");
    fixture.wait_terminal(&gen1.task_id).await;
    let result = fixture
        .service
        .child(&gen1.task_id)
        .and_then(|child| child.result)
        .expect("gen2 result");
    assert_eq!(result.result_revision, 2, "{result:?}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// N1: a queued stop whose settlement was frozen before the queue entry was closed must not
/// close the **next** generation of the same child.
///
/// Two stops of one queued child: the first freezes generation one and is paused before its
/// decision; the second observes the closed queue entry, settles generation one, and a resume
/// starts generation two. When the first wakes it still holds a token for run 1 — and must
/// observe, never publish a revision-2 record over the run that is actually going.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n1_a_frozen_queued_stop_cannot_close_the_next_generation() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("n1-double-cancel", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode("blocker for n1", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(blocker.status, "spawned", "{blocker:?}");
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode("n1 generation one", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(child.status, "queued", "{child:?}");
    let task_id = child.task_id.clone();
    let seam = SeamGuard::arm(&settlement_seam("cancel_after_freeze", &task_id, 1));
    let service = Arc::clone(&fixture.service);
    let first_id = task_id.clone();
    let first = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &first_id, "user_stop")
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the first stop froze generation one and paused before deciding"
    );
    // The second stop finds the queue entry already closed: nothing can start the run, so it
    // settles generation one itself.
    let second = fixture
        .service
        .cancel_child(TURN, SESSION, &task_id, "user_stop")
        .await
        .expect("the second stop answers");
    assert!(second.accepted && second.settled, "{second:?}");
    assert_eq!(
        fixture.store.task_generation(&task_id).expect("gen"),
        Some(1)
    );
    // Free the slot, then continue the child: generation two runs for real.
    fixture.allow_for("blocker for n1");
    fixture.wait_terminal(&blocker.task_id).await;
    let resumed = fixture
        .service
        .resume_child(TURN, SESSION, &task_id, "n1 generation two")
        .await
        .expect("the settled run can be continued");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    // The blocker was the only request so far: the stopped generation never ran.
    fixture.tap.wait_count(2).await;
    assert_eq!(fixture.child_phase(&task_id), Some(ChildPhase::Running));
    // Let the stale stop wake: it observes and returns; it must publish nothing.
    seam.release();
    let stale = first
        .await
        .expect("the first stop joins")
        .expect("the first stop answers");
    assert!(
        !stale.settled,
        "the stale stop must not claim a settlement for a run it no longer owns: {stale:?}"
    );
    assert_eq!(
        fixture.child_phase(&task_id),
        Some(ChildPhase::Running),
        "generation two is still the live run"
    );
    let results = fixture.store.task_results(TURN).expect("result rows");
    assert!(
        results
            .iter()
            .all(|row| !(row.task_id == task_id && row.result_revision == 2)),
        "the stale stop wrote a record for a run that is still going: {results:?}"
    );
    fixture.allow_for("n1 generation two");
    fixture.wait_terminal(&task_id).await;
    let result = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation two result");
    assert_eq!(result.kind, ResultKind::Committed, "{result:?}");
    assert_eq!(result.result_revision, 2, "{result:?}");
    assert!(
        fixture.tap.peak() <= 1,
        "the cap held while the stale stop was waking: {}",
        fixture.tap.peak()
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// N1, the admission half: an admission that has already lost the slot hands its settlement a
/// ticket for the run it owned. A resume that has since started the next generation must not be
/// closed by that ticket.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n1_an_admission_failure_cannot_settle_the_generation_that_replaced_it() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("n1-admission-failure", 1, TapMode::Text).await;
    let _blocker = fixture
        .spawn_mode(
            "blocker for admission failure",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode(
            "admission failure gen one",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    assert_eq!(child.status, "queued", "{child:?}");
    let task_id = child.task_id.clone();
    // The store refuses the queued -> running move, so the admission fails at the hand-over.
    let raw = refuse_running_state(&fixture.root, &task_id);
    let seam = SeamGuard::arm(&settlement_seam("admission_after_freeze", &task_id, 1));
    fixture.allow_for("blocker for admission failure");
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the failed admission froze generation one and paused before deciding"
    );
    // The admission's own store move already failed; the trigger is only about that one move, so
    // the next generation must be free to start normally.
    drop_trigger(&raw, &format!("refuse_running_{}", sanitize(&task_id)));
    let stopped = fixture
        .service
        .cancel_child(TURN, SESSION, &task_id, "user_stop")
        .await
        .expect("the stop answers");
    assert!(stopped.accepted && stopped.settled, "{stopped:?}");
    let resumed = fixture
        .service
        .resume_child(TURN, SESSION, &task_id, "admission failure generation two")
        .await
        .expect("the settled run can be continued");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    fixture.tap.wait_count(2).await;
    seam.release();
    assert_eq!(
        fixture.child_phase(&task_id),
        Some(ChildPhase::Running),
        "the stale admission's settlement must not close generation two"
    );
    fixture.allow_for("admission failure generation two");
    fixture.wait_terminal(&task_id).await;
    let result = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation two result");
    assert_eq!(result.kind, ResultKind::Committed, "{result:?}");
    assert_eq!(result.result_revision, 2, "{result:?}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// N2: a free slot belongs to the queue's head, not to the next spawn.
///
/// The window is the one between a settlement publishing its terminal phase (the slot is free)
/// and that settlement admitting the next queued child. A spawn arriving there used to take the
/// slot, because it only counted running children. It now hands the slot to the queue first, so
/// the child that has been waiting starts first at either cap.
async fn run_spawn_cannot_jump_the_queue(label: &str, cap: usize) {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(label, cap, TapMode::Text).await;
    let mut running = Vec::new();
    for index in 0..cap {
        let receipt = fixture
            .spawn_mode(
                &format!("holder {index}"),
                WorkspaceMode::ReadOnly,
                false,
                2,
            )
            .await;
        assert_eq!(receipt.status, "spawned", "{receipt:?}");
        running.push(receipt.task_id);
    }
    fixture.tap.wait_count(cap).await;
    let queued = fixture
        .spawn_mode("waiting head", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(queued.status, "queued", "{queued:?}");
    let seam = SeamGuard::arm("tasks.settlement.after_memory_update");
    let service = Arc::clone(&fixture.service);
    let cancel_id = running[0].clone();
    let stopped = tokio::spawn(async move { service.cancel(cancel_id.as_str()) });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the settlement published its phase and paused before admitting the queue"
    );
    // The slot is free in every observable sense, and the head has not been admitted yet.
    assert_eq!(
        fixture.child_phase(&queued.task_id),
        Some(ChildPhase::Queued)
    );
    let late = fixture
        .spawn_mode("late spawn", WorkspaceMode::ReadOnly, false, 2)
        .await;
    assert_eq!(
        late.status, "queued",
        "a spawn must not take the slot the queue's head is owed: {late:?}"
    );
    seam.release();
    assert!(stopped.await.expect("stop joins"));
    // The head takes the freed slot; the late spawn can only start once that slot frees again.
    fixture.tap.wait_count(cap + 1).await;
    assert_eq!(fixture.child_phase(&late.task_id), Some(ChildPhase::Queued));
    fixture.allow(8);
    fixture.wait_terminal(&queued.task_id).await;
    fixture.wait_terminal(&late.task_id).await;
    for remainder in running.iter().skip(1) {
        fixture.wait_terminal(remainder).await;
    }
    let requests = fixture.tap.requests();
    let head_at = requests
        .iter()
        .position(|body| request_contains(body, "waiting head"))
        .expect("the head ran");
    let late_at = requests
        .iter()
        .position(|body| request_contains(body, "late spawn"))
        .expect("the late spawn ran");
    assert!(
        head_at < late_at,
        "FIFO: the head started before the spawn that arrived after it was freed"
    );
    // The cap itself is the f2 group's claim; what this case proves is that the slot freed by a
    // settlement is handed to the queue's head instead of to the spawn that arrives in the
    // window — visible above as the head starting while the late spawn was still `queued`.
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n2_cap1_spawn_cannot_take_the_slot_the_queue_head_is_owed() {
    run_spawn_cannot_jump_the_queue("n2-cap1", 1).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n2_cap2_spawn_cannot_take_the_slot_the_queue_head_is_owed() {
    run_spawn_cannot_jump_the_queue("n2-cap2", 2).await;
}

/// N3c: a terminal row is the record's answer, not proof the child's processes are gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n3_a_terminal_child_with_a_live_process_is_not_reported_quiescent() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("n3-terminal-survivor", 1, TapMode::Text).await;
    let child = fixture
        .spawn_mode(
            "settles but leaves a process",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.tap.wait_count(1).await;
    fixture.allow_for("settles but leaves a process");
    fixture.wait_terminal(&child.task_id).await;
    let process = Arc::new(StubbornProcess::new("stuck probe"));
    fixture.service.processes().register(
        child.task_id.clone(),
        Arc::clone(&process) as Arc<dyn RegisteredProcess>,
    );
    let outcome = fixture
        .service
        .cancel_child(TURN, SESSION, &child.task_id, "user_stop")
        .await
        .expect("a stop of a settled child is answered");
    assert!(!outcome.accepted, "nothing was left to stop: {outcome:?}");
    assert_eq!(outcome.reason, "already_settled", "{outcome:?}");
    assert!(outcome.settled, "{outcome:?}");
    assert!(
        !outcome.quiescent,
        "a terminal record with a live process is not quiescent: {outcome:?}"
    );
    assert_eq!(
        outcome.processes_still_running,
        vec![format!("{}: stuck probe", child.task_id)],
        "{outcome:?}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// N3c: the survivors this answer carries are the closing observation, not the first probe's
/// list. A process that stops while the drain runs is stopped.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn n3_a_process_that_stops_during_the_drain_is_not_reported_as_a_survivor() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("n3-late-stop", 1, TapMode::Text).await;
    let process = Arc::new(LateStopProcess::new("late probe"));
    let child = fixture
        .spawn_mode(
            "cancelled while its probe stops",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.service.processes().register(
        child.task_id.clone(),
        Arc::clone(&process) as Arc<dyn RegisteredProcess>,
    );
    fixture.tap.wait_count(1).await;
    let service = Arc::clone(&fixture.service);
    let task_id = child.task_id.clone();
    let cancel = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &task_id, "user_stop")
            .await
    });
    // The probe is only proven stopped once the stop has asked it to terminate and the model
    // request behind the child is released: exactly the shape a real process exit has.
    assert!(process.wait_terminate(Duration::from_secs(10)));
    process.mark_stopped();
    fixture.allow_for("cancelled while its probe stops");
    let outcome = cancel
        .await
        .expect("the stop joins")
        .expect("the stop answers");
    assert!(outcome.accepted, "{outcome:?}");
    assert!(
        outcome.processes_still_running.is_empty(),
        "the closing observation found nothing running: {outcome:?}"
    );
    assert!(outcome.quiescent, "{outcome:?}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// Old-generation queued cancel: the first read saw generation one queued and the stop paused.
/// Generation one ends on its own, the child resumes as generation two, and the paused stop must
/// treat the observed generation as already over — never settle, cancel or drain generation two.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_stale_queued_cancel_does_not_cancel_the_resumed_generation() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("stale-queued-cancel", 1, TapMode::Text).await;
    let blocker = fixture
        .spawn_mode(
            "blocker for stale queued",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.tap.wait_count(1).await;
    let child = fixture
        .spawn_mode(
            "gen one finishes naturally",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    assert_eq!(child.status, "queued", "{child:?}");
    let task_id = child.task_id.clone();
    let seam = SeamGuard::arm("tasks.cancel.after_child_read");
    let service = Arc::clone(&fixture.service);
    let first_id = task_id.clone();
    let first = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &first_id, "user_stop")
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the old stop read generation one queued and paused"
    );
    fixture.allow_for("blocker for stale queued");
    fixture.wait_terminal(&blocker.task_id).await;
    fixture.tap.wait_count(2).await;
    assert_eq!(fixture.child_phase(&task_id), Some(ChildPhase::Running));
    fixture.allow_for("gen one finishes naturally");
    fixture.wait_terminal(&task_id).await;
    let gen1 = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation one result");
    assert_eq!(gen1.kind, ResultKind::Committed, "{gen1:?}");
    assert_eq!(gen1.result_revision, 1, "{gen1:?}");

    let resumed = fixture
        .service
        .resume_child(TURN, SESSION, &task_id, "gen two keeps going")
        .await
        .expect("generation two resumes");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    fixture.tap.wait_count(3).await;
    let process = Arc::new(CountingStubbornProcess::new("gen two probe"));
    fixture.service.processes().register(
        task_id.clone(),
        Arc::clone(&process) as Arc<dyn RegisteredProcess>,
    );
    seam.release();
    let stale = tokio::time::timeout(Duration::from_secs(5), first)
        .await
        .expect("the stale stop returns without draining generation two")
        .expect("the stale stop joins")
        .expect("the stale stop answers");
    assert!(
        !stale.accepted,
        "the observed generation had already ended: {stale:?}"
    );
    assert_eq!(stale.reason, "already_settled", "{stale:?}");
    assert!(!stale.cancel_requested, "{stale:?}");
    assert_eq!(
        fixture.child_phase(&task_id),
        Some(ChildPhase::Running),
        "generation two is still running: {stale:?}"
    );
    assert_eq!(
        process.terminate_count(),
        0,
        "the stale stop must not terminate generation two's process: {stale:?}"
    );
    assert!(
        stale.processes_still_running.is_empty(),
        "generation two's process is not the old run's survivor: {stale:?}"
    );
    fixture.allow_for("gen two keeps going");
    fixture.wait_terminal(&task_id).await;
    let gen2 = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation two result");
    assert_eq!(gen2.kind, ResultKind::Committed, "{gen2:?}");
    assert_eq!(gen2.result_revision, 2, "{gen2:?}");
    let requests = fixture.tap.requests();
    assert_eq!(
        requests
            .iter()
            .filter(|body| request_contains(body, "gen two keeps going"))
            .count(),
        1,
        "generation two ran exactly once"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// Old-generation running cancel: the stop read generation one running and paused; generation
/// one finished normally and generation two resumed. The old stop must not grab the new run's
/// token, terminate its processes or wait on its drain.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_stale_running_cancel_does_not_cancel_the_resumed_generation() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("stale-running-cancel", 1, TapMode::Text).await;
    let child = fixture
        .spawn_mode(
            "gen one finishes running",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.tap.wait_count(1).await;
    let task_id = child.task_id.clone();
    let seam = SeamGuard::arm("tasks.cancel.after_child_read");
    let service = Arc::clone(&fixture.service);
    let first_id = task_id.clone();
    let first = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &first_id, "user_stop")
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the old stop read generation one running and paused"
    );
    fixture.allow_for("gen one finishes running");
    fixture.wait_terminal(&task_id).await;
    let gen1 = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation one result");
    assert_eq!(gen1.kind, ResultKind::Committed, "{gen1:?}");
    let resumed = fixture
        .service
        .resume_child(TURN, SESSION, &task_id, "gen two after the pause")
        .await
        .expect("generation two resumes");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    fixture.tap.wait_count(2).await;
    let process = Arc::new(CountingStubbornProcess::new("gen two running probe"));
    fixture.service.processes().register(
        task_id.clone(),
        Arc::clone(&process) as Arc<dyn RegisteredProcess>,
    );
    seam.release();
    let stale = tokio::time::timeout(Duration::from_secs(5), first)
        .await
        .expect("the stale stop returns without draining generation two")
        .expect("the stale stop joins")
        .expect("the stale stop answers");
    assert!(
        !stale.accepted,
        "the observed generation had already ended: {stale:?}"
    );
    assert_eq!(stale.reason, "already_settled", "{stale:?}");
    assert!(!stale.cancel_requested, "{stale:?}");
    assert_eq!(
        fixture.child_phase(&task_id),
        Some(ChildPhase::Running),
        "generation two is still running: {stale:?}"
    );
    assert_eq!(
        process.terminate_count(),
        0,
        "the stale stop must not terminate generation two's process: {stale:?}"
    );
    assert!(
        stale.processes_still_running.is_empty(),
        "generation two's process is not the old run's survivor: {stale:?}"
    );
    fixture.allow_for("gen two after the pause");
    fixture.wait_terminal(&task_id).await;
    let gen2 = fixture
        .service
        .child(&task_id)
        .and_then(|child| child.result)
        .expect("generation two result");
    assert_eq!(gen2.kind, ResultKind::Committed, "{gen2:?}");
    assert_eq!(gen2.result_revision, 2, "{gen2:?}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The cancel note is generated from the final survivor list. A run that settled while a
/// registered process still cannot prove it stopped must never be described as if that process
/// were gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_drained_settle_with_a_surviving_process_does_not_say_it_was_gone() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("cancel-survivor-note", 1, TapMode::Text).await;
    let child = fixture
        .spawn_mode(
            "cancelled with a survivor",
            WorkspaceMode::ReadOnly,
            false,
            2,
        )
        .await;
    fixture.tap.wait_count(1).await;
    let process = Arc::new(CountingStubbornProcess::new("stubborn survivor"));
    fixture.service.processes().register(
        child.task_id.clone(),
        Arc::clone(&process) as Arc<dyn RegisteredProcess>,
    );
    let service = Arc::clone(&fixture.service);
    let task_id = child.task_id.clone();
    let cancel = tokio::spawn(async move {
        service
            .cancel_child(TURN, SESSION, &task_id, "user_stop")
            .await
    });
    assert!(
        process.wait_terminate(Duration::from_secs(10)),
        "the stop asked the registered process to terminate"
    );
    fixture.allow_for("cancelled with a survivor");
    let outcome = tokio::time::timeout(Duration::from_secs(10), cancel)
        .await
        .expect("the cancel returns")
        .expect("the cancel joins")
        .expect("the cancel answers");
    assert!(
        outcome.accepted && outcome.drained && outcome.settled,
        "{outcome:?}"
    );
    assert!(!outcome.quiescent && !outcome.pending, "{outcome:?}");
    assert!(
        outcome
            .processes_still_running
            .iter()
            .any(|line| line.contains("stubborn survivor")),
        "the final survivor list names the process: {outcome:?}"
    );
    assert!(
        !outcome.note.contains("were gone"),
        "the note must not say processes disappeared while the final survivor list is non-empty: {outcome:?}"
    );
    assert!(
        outcome.note.contains("still cannot prove they stopped"),
        "the note must be generated from the final survivor: {outcome:?}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}
