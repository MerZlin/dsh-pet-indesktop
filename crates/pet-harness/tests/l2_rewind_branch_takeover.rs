//! A restore that arrives the instant a turn's terminal is published takes the branch.
//!
//! `rewind.restore` judged the `(session, branch)` claim by turn id alone and answered
//! `-32602 invalid_params` / `branch is busy` whenever the claim named a different turn.
//! A claim whose `turn_terminal` is already durable is the finishing task's leftover,
//! not a running turn (`RunningTurn::settled`, the same reading `start_turn` makes), and
//! "the turn just ended, the result is wrong, take it back" is the only moment rewind is
//! ever used at. The refusal therefore closed the exact window the feature exists for.
//!
//! The same call had a second, quieter failure: the duplicate check read *any* claim as
//! "this restore already ran", so a leftover could answer `duplicate: true` for work that
//! had never been done — the user believes the files came back, and they did not.
//!
//! The window cannot be reached from outside, so the test enters it from the inside: the
//! transport's `durable` hook is called by the loop right after the terminal is
//! published, and that is where the restore is asked for. What is asserted is not "it
//! stopped saying busy":
//!
//! * the restore reports a *new* turn and `duplicate: false`;
//! * that turn really runs to a terminal;
//! * the file really holds its old bytes again;
//! * a second identical call comes back `duplicate: true` instead of doing it twice;
//! * and a branch that genuinely has a running turn is still refused — the first
//!   assertion above is not passing because the check was deleted.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{
    BoxFut, ModelCapabilities, ModelLimits, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink,
};
use pet_kernel::{AcceptOutcome, CancelToken, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::{
    ApprovalFanoutReply, ApprovalFanoutRequest, Backend, DisplayFanout, Fanout, RpcCode, RpcFault,
};

const SESSION: &str = "session:takeover";
const BRANCH: &str = "branch:main";
/// One statement of intent per restore; the derived turn id is a function of it, which is
/// what makes the second call a duplicate of the first rather than a second restore.
const MUTATION: &str = "mutation:takeover";
const ORIGINAL: &[u8] = b"original A";
const WRITTEN: &[u8] = b"tool B";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-takeover-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:takeover",
        "instance:takeover",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

/// A deterministic pause point inside the restore turn, outside any branch lock.
///
/// `durable` runs while the branch publication gate is held and that gate is not
/// reentrant, so a harness call from inside it that itself publishes (a steering refusal
/// does) would deadlock. The restore turn's `model_limits` call is the first point after
/// its intent is durable and after the gate is released, while its claim is still live;
/// holding it there lets the test ask about steering from outside the gate.
struct ProviderGate {
    armed: AtomicBool,
    reached: AtomicBool,
    reached_notify: tokio::sync::Notify,
    released: Mutex<bool>,
    release_notify: Condvar,
}

impl ProviderGate {
    fn new() -> Arc<ProviderGate> {
        Arc::new(ProviderGate {
            armed: AtomicBool::new(false),
            reached: AtomicBool::new(false),
            reached_notify: tokio::sync::Notify::new(),
            released: Mutex::new(false),
            release_notify: Condvar::new(),
        })
    }

    fn arm(&self) {
        self.armed.store(true, Ordering::SeqCst);
    }

    fn pause_if_armed(&self) {
        if !self.armed.swap(false, Ordering::SeqCst) {
            return;
        }
        self.reached.store(true, Ordering::SeqCst);
        self.reached_notify.notify_one();
        let mut released = self
            .released
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        while !*released {
            released = self
                .release_notify
                .wait(released)
                .unwrap_or_else(|poison| poison.into_inner());
        }
    }

    async fn wait_until_reached(&self) {
        loop {
            let notified = self.reached_notify.notified();
            if self.reached.load(Ordering::SeqCst) {
                return;
            }
            notified.await;
        }
    }

    fn release(&self) {
        let mut released = self
            .released
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        *released = true;
        self.release_notify.notify_all();
    }
}

/// Releases the provider on every exit, including an assertion failure, so no worker stays
/// parked in `model_limits` while the test runtime shuts down.
struct ReleaseGate(Arc<ProviderGate>);

impl Drop for ReleaseGate {
    fn drop(&mut self) {
        self.0.release();
    }
}

struct GatedProvider {
    inner: ScriptedProvider,
    gate: Arc<ProviderGate>,
}

impl Provider for GatedProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.gate.pause_if_armed();
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.inner.stream(request, sink, cancel)
    }
}

/// What the probe saw when it asked for the restore from inside the publication.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Attempt {
    Accepted { turn_id: String, duplicate: bool },
    Refused { code: String, message: String },
    Unreadable { message: String },
}

struct TerminalProbe {
    harness: Mutex<Option<Arc<Harness>>>,
    attempts: Mutex<Vec<Attempt>>,
    attempted: tokio::sync::Notify,
    revision: Mutex<Option<String>>,
    source_turn: Mutex<Option<String>>,
    /// The source turn's terminal payload. It is kept so a failing assertion can say
    /// *why* the turn ended the way it did instead of only that the file is unchanged.
    terminal: Mutex<Option<Value>>,
    /// The restore turn's own terminal, observed after the branch gate was released.
    restore_terminal: Mutex<Option<Value>>,
    restore_terminal_seen: tokio::sync::Notify,
    gate: Arc<ProviderGate>,
    note: PathBuf,
    /// What the file held at the instant the restore was asked for. The restore itself is
    /// a spawned turn that finishes in tens of milliseconds, so by the time the test reads
    /// the file the bytes are already back — the current content cannot prove the source
    /// turn wrote at all. This snapshot can.
    file_at_restore: Mutex<Option<Vec<u8>>>,
}

impl TerminalProbe {
    fn new(note: PathBuf, gate: Arc<ProviderGate>) -> Arc<TerminalProbe> {
        Arc::new(TerminalProbe {
            harness: Mutex::new(None),
            attempts: Mutex::new(Vec::new()),
            attempted: tokio::sync::Notify::new(),
            revision: Mutex::new(None),
            source_turn: Mutex::new(None),
            terminal: Mutex::new(None),
            restore_terminal: Mutex::new(None),
            restore_terminal_seen: tokio::sync::Notify::new(),
            gate,
            note,
            file_at_restore: Mutex::new(None),
        })
    }

    fn file_at_restore(&self) -> Option<Vec<u8>> {
        self.file_at_restore.lock().expect("probe file").clone()
    }

    fn attach(&self, harness: Arc<Harness>) {
        *self.harness.lock().expect("probe harness") = Some(harness);
    }

    fn attempts(&self) -> Vec<Attempt> {
        self.attempts.lock().expect("probe attempts").clone()
    }

    fn terminal(&self) -> String {
        match self.terminal.lock().expect("probe terminal").as_ref() {
            Some(payload) => payload.to_string(),
            None => "<no terminal seen>".to_string(),
        }
    }

    fn source_turn(&self) -> String {
        self.source_turn
            .lock()
            .expect("probe source turn")
            .clone()
            .expect("the probe named the turn it is undoing")
    }

    async fn wait_restore_terminal(&self) -> Value {
        loop {
            let notified = self.restore_terminal_seen.notified();
            if let Some(payload) = self
                .restore_terminal
                .lock()
                .expect("probe restore terminal")
                .clone()
            {
                return payload;
            }
            notified.await;
        }
    }

    fn restore(&self, harness: &Harness, source: &str) -> Attempt {
        let identity = identity();
        let read = harness.rewind_read(&identity, source);
        let entries = match read {
            Ok(value) => value,
            Err(fault) => {
                return Attempt::Unreadable {
                    message: fault.message,
                }
            }
        };
        let revision = match entries["revision"].as_str() {
            Some(revision) => revision.to_string(),
            None => {
                return Attempt::Unreadable {
                    message: format!("rewind.read carried no revision: {entries}"),
                }
            }
        };
        *self.revision.lock().expect("probe revision") = Some(revision.clone());
        let params = json!({
            "sourceTurnId": source,
            "mutationId": MUTATION,
            "expectedRevision": revision,
        });
        match harness.rewind_restore(&identity, &params) {
            Ok(reply) => Attempt::Accepted {
                turn_id: reply["turnId"].as_str().unwrap_or_default().to_string(),
                duplicate: reply["duplicate"].as_bool().unwrap_or(true),
            },
            Err(RpcFault { code, message, .. }) => Attempt::Refused {
                code: format!("{code:?}"),
                message,
            },
        }
    }
}

impl Fanout for TerminalProbe {
    fn durable(&self, event: &EventEnvelope) {
        if event
            .identity
            .turn_id
            .as_deref()
            .is_some_and(|id| id.starts_with("turn:rewind-"))
        {
            if event.category == Category::UserIntent {
                // The restore turn's intent is durable and the next call before any tool
                // runs is `model_limits`, outside the branch publication gate. Arm the hold
                // there instead of calling back into the harness from inside this gate.
                self.gate.arm();
            } else if event.category == Category::TurnTerminal {
                *self
                    .restore_terminal
                    .lock()
                    .expect("probe restore terminal") = Some(event.payload.clone());
                self.restore_terminal_seen.notify_one();
            }
            return;
        }
        if event.category != Category::TurnTerminal {
            return;
        }
        *self.terminal.lock().expect("probe terminal") = Some(event.payload.clone());
        // Taken before the restore is asked for: this is the only moment the file still
        // shows what the source turn did.
        *self.file_at_restore.lock().expect("probe file") = std::fs::read(&self.note).ok();
        let harness = self
            .harness
            .lock()
            .expect("probe harness")
            .clone()
            .expect("the probe is attached before the turn starts");
        let source = event
            .identity
            .turn_id
            .clone()
            .unwrap_or_else(|| panic!("a terminal names its turn: {event:?}"));
        *self.source_turn.lock().expect("probe source turn") = Some(source.clone());
        // The instant the terminal is published: is the branch takeable?
        let attempt = self.restore(&harness, &source);
        self.attempts.lock().expect("probe attempts").push(attempt);
        self.attempted.notify_one();
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("the probe never asks for approval") })
    }
}

/// The refusal a restore asked for while the source turn was genuinely running.
#[derive(Clone, Debug)]
struct RunningAttempt {
    running_turn: Option<String>,
    outcome: Attempt,
    data: Option<Value>,
}

struct RefusalProbe {
    harness: Mutex<Option<Arc<Harness>>>,
    attempt: Mutex<Option<RunningAttempt>>,
    attempted: tokio::sync::Notify,
    terminal: Mutex<Option<Value>>,
    terminal_seen: tokio::sync::Notify,
}

impl RefusalProbe {
    fn new() -> Arc<RefusalProbe> {
        Arc::new(RefusalProbe {
            harness: Mutex::new(None),
            attempt: Mutex::new(None),
            attempted: tokio::sync::Notify::new(),
            terminal: Mutex::new(None),
            terminal_seen: tokio::sync::Notify::new(),
        })
    }

    fn attach(&self, harness: Arc<Harness>) {
        *self.harness.lock().expect("probe harness") = Some(harness);
    }

    fn attempt(&self) -> Option<RunningAttempt> {
        self.attempt.lock().expect("probe attempt").clone()
    }

    async fn wait_terminal(&self) -> Value {
        loop {
            let notified = self.terminal_seen.notified();
            if let Some(payload) = self.terminal.lock().expect("probe terminal").clone() {
                return payload;
            }
            notified.await;
        }
    }
}

impl Fanout for RefusalProbe {
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::TurnTerminal {
            *self.terminal.lock().expect("probe terminal") = Some(event.payload.clone());
            self.terminal_seen.notify_one();
            return;
        }
        if event.category != Category::ToolResult {
            return;
        }
        if self.attempt.lock().expect("probe attempt").is_some() {
            return;
        }
        let harness = self
            .harness
            .lock()
            .expect("probe harness")
            .clone()
            .expect("the probe is attached before the turn starts");
        let Some(source) = event.identity.turn_id.clone() else {
            return;
        };
        let scope = identity();
        let running_turn = harness.running_turn(SESSION, BRANCH);
        let mut data = None;
        let outcome = match harness.rewind_read(&scope, &source) {
            Ok(read) => match read["revision"].as_str() {
                Some(revision) => {
                    let params = json!({
                        "sourceTurnId": source,
                        "mutationId": MUTATION,
                        "expectedRevision": revision,
                    });
                    match harness.rewind_restore(&scope, &params) {
                        Ok(reply) => Attempt::Accepted {
                            turn_id: reply["turnId"].as_str().unwrap_or_default().to_string(),
                            duplicate: reply["duplicate"].as_bool().unwrap_or(true),
                        },
                        Err(RpcFault {
                            code,
                            message,
                            data: fault_data,
                            ..
                        }) => {
                            data = fault_data;
                            Attempt::Refused {
                                code: format!("{code:?}"),
                                message,
                            }
                        }
                    }
                }
                None => Attempt::Unreadable {
                    message: format!("rewind.read carried no revision: {read}"),
                },
            },
            Err(fault) => Attempt::Unreadable {
                message: fault.message,
            },
        };
        *self.attempt.lock().expect("probe attempt") = Some(RunningAttempt {
            running_turn,
            outcome,
            data,
        });
        self.attempted.notify_one();
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("the probe never asks for approval") })
    }
}

fn harness_with(root: &Path, note: &Path, gate: Arc<ProviderGate>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:takeover".to_string();
    config.instance_id = "instance:takeover".to_string();
    config.instance_epoch = 1;
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(note),
                "content": String::from_utf8_lossy(WRITTEN),
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("wrote the note"),
        ScriptedTurn::text("unused"),
    ]);
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(GatedProvider {
                inner: ScriptedProvider::new(script),
                gate,
            })),
    )
}

/// Submit one turn and return the id the harness gave it.
fn submit(harness: &Harness, submission: &str, text: &str) -> String {
    let identity = identity();
    let payload = json!({ "text": text });
    let receipt = match harness.accept(&identity, submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, submission, &payload)
        .expect("the turn starts")
        .expect("the harness names the turn it started")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_restore_made_when_the_terminal_is_published_takes_the_branch() {
    let root = temp_root("settled");
    let note = root.join("workspace").join("note.txt");
    std::fs::write(&note, ORIGINAL).expect("the note starts at its original bytes");
    let gate = ProviderGate::new();
    let harness = harness_with(&root, &note, Arc::clone(&gate));
    let probe = TerminalProbe::new(note.clone(), Arc::clone(&gate));
    probe.attach(Arc::clone(&harness));
    harness.attach_fanout(probe.clone());

    let source_turn = submit(&harness, "submission:takeover-1", "write the note");

    tokio::time::timeout(Duration::from_secs(20), probe.attempted.notified())
        .await
        .expect("the source terminal callback attempted the restore");
    // The bytes may already be back — the restore finishes in tens of milliseconds —
    // so "the turn really wrote" is answered by the snapshot taken at the window itself.
    assert_eq!(
        probe.file_at_restore().as_deref(),
        Some(WRITTEN),
        "the turn under test really wrote the file before the restore was asked for; its \
         terminal was {}",
        probe.terminal()
    );
    let attempts = probe.attempts();
    assert_eq!(
        attempts.len(),
        1,
        "the probe made exactly one attempt: {attempts:?}"
    );
    let restore_turn = match &attempts[0] {
        Attempt::Accepted { turn_id, duplicate } => {
            assert!(
                !*duplicate,
                "a restore asked for in that window is work not yet done; it was answered \
                 as a duplicate — the files would never come back"
            );
            assert!(
                turn_id.starts_with("turn:"),
                "the harness names the turn it started: {turn_id}"
            );
            assert_ne!(
                turn_id, &source_turn,
                "the restore became a new turn, not the turn it is undoing"
            );
            turn_id.clone()
        }
        other => panic!(
            "a restore asked for the instant the terminal was published must take the \
             branch; it was {other:?} — that is the window where the branch was still \
             claimed by the turn whose terminal every client had already seen"
        ),
    };

    // The restore turn is now held after its intent is durable, outside the branch
    // publication gate, with its claim live. A steering submission aimed at it must be
    // refused without re-entering the gate from the publication callback.
    let release = ReleaseGate(Arc::clone(&gate));
    tokio::time::timeout(Duration::from_secs(20), gate.wait_until_reached())
        .await
        .expect("the restore turn reached its held point after publishing its intent");
    assert_eq!(
        harness.running_turn(SESSION, BRANCH).as_deref(),
        Some(restore_turn.as_str()),
        "the restore turn owns the branch while it is running"
    );
    let payload = json!({
        "intentKind": "steering",
        "turnId": restore_turn,
        "text": "cannot steer a restore",
    });
    let submission = "submission:rewind-steer";
    let scope = identity();
    let receipt = harness
        .accept(&scope, submission, &payload, None)
        .expect("the steering submission is accepted before refusal");
    let fault = harness
        .start_turn(&scope, receipt.receipt(), submission, &payload)
        .expect_err("a restore turn must not accept steering");
    assert_eq!(
        fault.code,
        RpcCode::NotAttached,
        "cannot steer a restore: {}",
        fault.message
    );
    assert_eq!(
        harness.running_turn(SESSION, BRANCH).as_deref(),
        Some(restore_turn.as_str()),
        "the refused steering left the restore turn in place"
    );
    drop(release);

    let restore_terminal =
        tokio::time::timeout(Duration::from_secs(20), probe.wait_restore_terminal())
            .await
            .expect("the restore turn published its own terminal");
    assert_eq!(
        restore_terminal["terminalState"],
        json!("delivered_unverified"),
        "the restore turn ran to a terminal: {restore_terminal}"
    );
    assert_eq!(
        harness.running_turn(SESSION, BRANCH),
        None,
        "the published terminal released the restore turn's claim"
    );
    assert_eq!(
        std::fs::read(&note).expect("the note is readable"),
        ORIGINAL,
        "the restore ({restore_turn}) really put the old bytes back, not just accepted the \
         request"
    );

    // The same statement again is the same turn: no second restore, no second write.
    let again = probe.restore(&harness, &probe.source_turn());
    match again {
        Attempt::Accepted { turn_id, duplicate } => {
            assert!(
                duplicate,
                "repeating the same restore is a duplicate: {turn_id}"
            );
            assert_eq!(
                turn_id, restore_turn,
                "a duplicate names the turn it repeats"
            );
        }
        other => panic!("repeating the same restore must be a duplicate, not {other:?}"),
    }
    assert_eq!(
        std::fs::read(&note).expect("the note is readable"),
        ORIGINAL,
        "the duplicate did not run the restore a second time"
    );
}

/// Negative control: a branch that really has a running turn still refuses the restore,
/// and says *which* turn holds it instead of a bare "busy". Without this the test above
/// would also pass if the branch check had simply been deleted.
#[tokio::test(flavor = "multi_thread")]
async fn a_restore_is_refused_while_the_turn_really_runs() {
    let root = temp_root("running");
    let note = root.join("workspace").join("note.txt");
    std::fs::write(&note, ORIGINAL).expect("the note starts at its original bytes");
    let harness = harness_with(&root, &note, ProviderGate::new());
    let probe = RefusalProbe::new();
    probe.attach(Arc::clone(&harness));
    harness.attach_fanout(probe.clone());

    let source_turn = submit(&harness, "submission:busy-1", "write the note");

    // The tool result is durable and the turn has not published a terminal yet: the
    // branch is genuinely running at this exact point. Ask from inside that boundary
    // instead of polling for a moment that may already have passed.
    tokio::time::timeout(Duration::from_secs(20), probe.attempted.notified())
        .await
        .expect("the running turn reached its tool result and the probe attempted the restore");
    let attempt = probe.attempt().expect("the probe recorded its attempt");
    assert_eq!(
        attempt.running_turn.as_deref(),
        Some(source_turn.as_str()),
        "the branch really claimed the running turn when the restore was asked for"
    );
    match attempt.outcome {
        Attempt::Refused { code, message } => {
            assert_eq!(
                code,
                format!("{:?}", RpcCode::ProtocolViolation),
                "a running turn refuses with protocol_violation, not a malformed request: {message}"
            );
            assert!(
                message.contains("already running") || message.contains("not proven stopped"),
                "the refusal says what holds the branch: {message}"
            );
            let names_the_turn = attempt
                .data
                .as_ref()
                .and_then(|data| data.get("runningTurnId"))
                .and_then(Value::as_str);
            assert_eq!(
                names_the_turn,
                Some(source_turn.as_str()),
                "the refusal names the running turn: {:?}",
                attempt.data
            );
        }
        other => panic!(
            "a restore asked for while the turn truly runs must be refused; it was {other:?}"
        ),
    }
    tokio::time::timeout(Duration::from_secs(20), probe.wait_terminal())
        .await
        .expect("the running turn published its terminal");
    assert_eq!(
        harness.running_turn(SESSION, BRANCH),
        None,
        "the published terminal released the branch"
    );
}
