//! `exec.start` / `exec.list` / `exec.stop`: a process the model asked to keep running.
//!
//! `exec.run` cannot express this. It waits for the program to exit, so the whole shape of
//! "start a local server, look at it, stop it" — or "kick off the long build while I keep
//! reading" — is refused by construction today. What this module adds is not a prompt, it is
//! **a lifecycle with an owner**:
//!
//! - every process is registered under a task id, and the id is bound to the **turn** that
//!   started it, or — after the user retains it — to the **session** the turn ran in;
//! - the turn's own cancel token stops it: the supervisor thread watches the token it was
//!   handed, so cancelling the turn kills the process tree even though the tool call has long
//!   returned. Retaining disarms that token, and only the user can retain;
//! - a later turn's first `exec.*` call stops whatever an earlier turn left behind, and says so
//!   instead of listing a process nobody owns — but only what is still *turn*-owned, and only
//!   inside the same session;
//! - there is a ceiling on how many may run at once and on how long one may live. The implicit
//!   deadline is what retaining lifts; an explicit `lifetimeMs` outlives the retain;
//! - the process sits in a job object with kill-on-close, so the handle going away (including
//!   this process exiting) takes the whole tree with it.
//!
//! What it deliberately does **not** do is the upstream "long-running commands automatically
//! move to background" with an unbounded `timeoutMs: -1`. Going to the background is the
//! model's explicit statement here. The model may *ask* for a keep-alive
//! (`keepAlive: "request"`), and that request only makes the page offer the choice — it never
//! grants session ownership to itself.
//!
//! One control lock serialises every decision about a registered process (retain, stop, the
//! turn-end settlement), and each decision is a durable record written **before** the answer
//! that reports it. A host that offers the retain button cannot end up with a receipt for a
//! record that was never written.
//!
//! Output previews are bounded at 1 MiB per stream. When the host supplies the blob port,
//! the same pass that feeds the preview also lands the raw stream in the existing blob store
//! as ordered chunks (`stream`/`offset`/`length`/`ref`) and then as one complete reference, so
//! a running service's log can be paged byte for byte instead of guessed at from a preview.
//! Turn completion stops its *own* processes and waits for their output readers; a retained
//! service is no longer turn-owned work, so turn quiescence never claims it stopped.

use std::collections::BTreeMap;
use std::io::Read;
use std::process::Child;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, Tool, ToolContext, ToolDescriptor,
    ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::process_tree::ProcessTree;

pub const EXEC_START_VERSION: &str = "2";
pub const EXEC_LIST_VERSION: &str = "2";
pub const EXEC_STOP_VERSION: &str = "2";

/// How many background processes one deployment may have at once.
///
/// A ceiling rather than a queue: a fifth request is refused and told which ids are running,
/// because a silently queued process would start at a moment nobody asked for.
pub const MAX_BACKGROUND_PROCESSES: usize = 4;

/// The most bytes kept from one stream. Bytes past it are counted, not silently dropped.
pub const BACKGROUND_CAPTURE_BYTES: usize = 1024 * 1024;

/// How many bytes of one stream land in one ordered log chunk.
///
/// The chunks are how a log that is still being written can be paged without pretending the
/// preview is the whole thing: each one is a real blob reference with the offset it starts at.
pub const BACKGROUND_LOG_CHUNK_BYTES: usize = 64 * 1024;

/// The default and maximum lifetime of one background process.
///
/// Nothing runs for ever by itself, including "a server I will need later": a process that
/// outlives its turn by hours with nobody watching is exactly the wild process this must not be.
/// The implicit deadline is what the user's retain lifts; an explicit `lifetimeMs` is not.
pub const BACKGROUND_LIFETIME_DEFAULT_MS: u64 = 10 * 60 * 1000;
pub const BACKGROUND_LIFETIME_MAX_MS: u64 = 30 * 60 * 1000;

/// How often the supervisor looks at the child, the tree and the turn.
const POLL_INTERVAL: Duration = Duration::from_millis(50);

/// How long `exec.stop` waits for the supervisor to confirm the tree is empty.
const STOP_CONFIRM: Duration = Duration::from_secs(5);

/// The value `activeProcesses` carries when the tree cannot be enumerated.
const ACTIVE_UNKNOWN: u64 = u64::MAX;

/// What a registered process is doing, as the answer reports it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Life {
    Running,
    Exited,
    Stopped,
    /// The supervisor could not ask the child any more: the answer says so rather than guessing
    /// "exited" or "running".
    Unknown,
}

impl Life {
    fn label(self) -> &'static str {
        match self {
            Life::Running => "running",
            Life::Exited => "exited",
            Life::Stopped => "stopped",
            Life::Unknown => "unknown",
        }
    }
}

/// Who holds a registered process right now.
///
/// The distinction is the whole of "retain": `Turn` is the ordinary ownership every
/// `exec.start` has (this turn's cancel and this turn's end stop it), and `Session` is what the
/// user's own retain turns it into (it lives until the user stops it, the session ends or the
/// product exits). There is no third state and no "run level": a service is either this turn's
/// work or the session's.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OwnerScope {
    Turn,
    Session,
}

impl OwnerScope {
    pub fn label(self) -> &'static str {
        match self {
            OwnerScope::Turn => "turn",
            OwnerScope::Session => "session",
        }
    }
}

/// One control decision about a registered process, as the durable log receives it.
///
/// The fields are the ones a later reader needs to answer "who kept this running, under which
/// identity, at which revision, and until when" without asking this process — which is the
/// point of writing it down before the answer goes out.
#[derive(Clone, Debug)]
pub struct RetentionRecord {
    /// `retain` or `stop`.
    pub kind: &'static str,
    pub task_id: String,
    pub program: String,
    /// The scope after the decision, and the one it had before.
    pub scope: &'static str,
    pub previous_scope: &'static str,
    pub owner_session_id: String,
    pub owner_turn_id: Option<String>,
    /// The revision the decision produces.
    pub revision: u64,
    /// The identity that started the process, and the one that made this decision.
    pub creation_identity: pet_kernel::Identity,
    pub actor: pet_kernel::Identity,
    pub retained_at: Option<String>,
    /// The deadline still in force, if any, and what kind it is (`explicit` or `session_end`).
    pub deadline_at: Option<String>,
    pub deadline_scope: &'static str,
    /// Whether the process was still running at the moment of the decision.
    pub still_running: bool,
}

/// Where the control records are written.
///
/// One method: the implementation writes the record durably and answers the id of the record
/// it wrote, because that id is what the receipt hands back as the reference to the user's own
/// action. An `Err` means nothing was written, and the caller must not report success — a
/// retain that was only decided in memory is a claim about a restart that would not hold.
pub trait RetentionLog: Send + Sync {
    fn record(&self, record: &RetentionRecord) -> Result<String, String>;
}

/// Why a control action did not happen.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ControlRefusal {
    /// This session holds no such process.
    UnknownTask {
        task_id: String,
        running: Vec<String>,
    },
    /// The process belongs to another session: a page in one session cannot keep or stop
    /// another session's service.
    NotOwner {
        task_id: String,
        owner_session_id: String,
    },
    /// The caller's revision is not the current one.
    RevisionConflict {
        task_id: String,
        expected: u64,
        current: u64,
    },
    /// A process that is no longer running cannot be retained.
    NotRetainable {
        task_id: String,
        state: &'static str,
        stop_reason: Option<String>,
    },
    /// The durable record could not be written, so nothing was decided.
    NotRecorded { task_id: String, error: String },
}

impl ControlRefusal {
    pub fn reason(&self) -> &'static str {
        match self {
            ControlRefusal::UnknownTask { .. } => "unknown_task",
            ControlRefusal::NotOwner { .. } => "not_owner",
            ControlRefusal::RevisionConflict { .. } => "revision_conflict",
            ControlRefusal::NotRetainable { .. } => "not_retainable",
            ControlRefusal::NotRecorded { .. } => "not_recorded",
        }
    }

    pub fn task_id(&self) -> &str {
        match self {
            ControlRefusal::UnknownTask { task_id, .. }
            | ControlRefusal::NotOwner { task_id, .. }
            | ControlRefusal::RevisionConflict { task_id, .. }
            | ControlRefusal::NotRetainable { task_id, .. }
            | ControlRefusal::NotRecorded { task_id, .. } => task_id,
        }
    }

    pub fn message(&self) -> String {
        match self {
            ControlRefusal::UnknownTask { task_id, running } => {
                let known = if running.is_empty() {
                    "none is running".to_string()
                } else {
                    format!("running: {}", running.join(", "))
                };
                format!("this session holds no background process {task_id:?} ({known})")
            }
            ControlRefusal::NotOwner {
                task_id,
                owner_session_id,
            } => format!(
                "background process {task_id} belongs to session {owner_session_id}: a view in \
                 another session can neither keep it running nor stop it"
            ),
            ControlRefusal::RevisionConflict {
                task_id,
                expected,
                current,
            } => format!(
                "background process {task_id} is at revision {current}, not the {expected} this \
                 call expected; the view was reading an older state, so nothing was changed"
            ),
            ControlRefusal::NotRetainable {
                task_id,
                state,
                stop_reason,
            } => format!(
                "background process {task_id} is {state}{}: only a running process can be kept \
                 running",
                stop_reason
                    .as_deref()
                    .map(|reason| format!(" ({reason})"))
                    .unwrap_or_default()
            ),
            ControlRefusal::NotRecorded { task_id, error } => format!(
                "the decision about background process {task_id} could not be recorded ({error}), \
                 so it was not applied"
            ),
        }
    }

    pub fn to_value(&self) -> Value {
        let mut value = json!({
            "reason": self.reason(),
            "taskId": self.task_id(),
            "message": self.message(),
        });
        match self {
            ControlRefusal::RevisionConflict {
                expected, current, ..
            } => {
                value["expectedRevision"] = json!(expected);
                value["revision"] = json!(current);
            }
            ControlRefusal::NotOwner {
                owner_session_id, ..
            } => value["ownerSessionId"] = json!(owner_session_id),
            ControlRefusal::UnknownTask { running, .. } => value["running"] = json!(running),
            ControlRefusal::NotRetainable {
                state, stop_reason, ..
            } => {
                value["state"] = json!(state);
                value["stopReason"] = json!(stop_reason);
            }
            ControlRefusal::NotRecorded { error, .. } => value["error"] = json!(error),
        }
        value
    }
}

/// The answer one control action produced.
#[derive(Clone, Debug)]
pub struct ControlAnswer {
    pub task_id: String,
    pub scope: OwnerScope,
    pub owner_session_id: String,
    pub revision: u64,
    pub state: &'static str,
    pub stop_reason: Option<String>,
    pub active_processes: Option<u64>,
    /// True when this call changed nothing because the state it asked for was already the
    /// state: repeating a retain or a stop is not a second act.
    pub duplicate: bool,
    pub retained_at: Option<String>,
    pub deadline_at: Option<String>,
    pub deadline_scope: &'static str,
    /// The durable record of the user action this answer is about.
    pub user_action_event: Option<String>,
}

impl ControlAnswer {
    pub fn to_value(&self) -> Value {
        json!({
            "taskId": self.task_id,
            "ownerScope": self.scope.label(),
            "ownerSessionId": self.owner_session_id,
            "revision": self.revision,
            "state": self.state,
            "stopReason": self.stop_reason,
            "activeProcesses": match self.active_processes {
                Some(count) => json!(count),
                None => Value::Null,
            },
            "duplicate": self.duplicate,
            "retainedAt": self.retained_at,
            "deadlineAt": self.deadline_at,
            "deadlineScope": self.deadline_scope,
            "userActionEventRef": self.user_action_event,
        })
    }
}

/// One ordered piece of one stream, as it landed in the existing blob store.
///
/// `offset`/`length` place it in the stream and `blob` is where its bytes are. A chunk whose
/// write failed keeps its place in the sequence with `blob: None` and the error, because a log
/// with a hole in it must say so instead of looking continuous.
#[derive(Clone)]
struct LogChunk {
    sequence: u64,
    offset: u64,
    length: u64,
    blob: Option<pet_kernel::BlobRef>,
    error: Option<String>,
}

impl LogChunk {
    fn to_value(&self, stream: &str) -> Value {
        json!({
            "stream": stream,
            "sequence": self.sequence,
            "offset": self.offset,
            "length": self.length,
            "blobRef": self.blob,
            "error": self.error,
        })
    }
}

/// One stream, bounded, with what it cost to bound it.
#[derive(Default)]
struct Capture {
    kept: Vec<u8>,
    omitted: u64,
    complete: bool,
    blob: Option<pet_kernel::BlobRef>,
    error: Option<String>,
    /// Every chunk that landed, in order — plus the ones that did not.
    chunks: Vec<LogChunk>,
}

impl Capture {
    fn push(&mut self, chunk: &[u8]) {
        let room = BACKGROUND_CAPTURE_BYTES.saturating_sub(self.kept.len());
        let take = room.min(chunk.len());
        self.kept.extend_from_slice(&chunk[..take]);
        self.omitted += (chunk.len() - take) as u64;
    }

    fn text(&self) -> String {
        String::from_utf8_lossy(&self.kept).to_string()
    }

    /// How many chunks are missing from the sequence: anything but zero means the log cannot
    /// be reassembled from its references alone.
    fn missing_chunks(&self) -> usize {
        self.chunks
            .iter()
            .filter(|chunk| chunk.blob.is_none())
            .count()
    }

    fn log_bytes(&self) -> u64 {
        self.chunks
            .iter()
            .filter(|chunk| chunk.blob.is_some())
            .map(|chunk| chunk.length)
            .sum()
    }

    fn to_value(&self, stream: &str) -> Value {
        json!({
            "text": self.text(),
            "keptBytes": self.kept.len(),
            "omittedBytes": self.omitted,
            "complete": self.complete,
            "blobRef": self.blob,
            "blobError": self.error,
            "readWith": "blob.read (encoding=base64 for non-UTF8, offset=0)",
            // The preview above is bounded; the log below is the whole stream, one entry per
            // chunk, and it says so when a chunk is missing.
            "chunkBytes": BACKGROUND_LOG_CHUNK_BYTES,
            "logBytes": self.log_bytes(),
            "missingChunks": self.missing_chunks(),
            "chunks": self
                .chunks
                .iter()
                .map(|chunk| chunk.to_value(stream))
                .collect::<Vec<Value>>(),
        })
    }
}

type SharedCapture = Arc<Mutex<Capture>>;

/// What the supervisor publishes and the tools read.
struct Shared {
    life: Mutex<Life>,
    exit_code: Mutex<Option<i64>>,
    reason: Mutex<Option<String>>,
    /// `ACTIVE_UNKNOWN` when the platform cannot enumerate a tree.
    active: AtomicU64,
    stop: AtomicBool,
    finished: AtomicBool,
    /// Whether the turn's cancel token still reaches this process. Retaining disarms it, and
    /// the supervisor re-reads it every pass, so "retained" and "the turn was cancelled" cannot
    /// both decide the same process.
    turn_cancel_armed: AtomicBool,
    /// Whether the implicit lifetime still reaches this process. Only a retain with no explicit
    /// deadline lifts it; an explicit `lifetimeMs` stays in force.
    lifetime_enforced: AtomicBool,
    stdout: SharedCapture,
    stderr: SharedCapture,
}

impl Shared {
    fn new() -> Arc<Shared> {
        Arc::new(Shared {
            life: Mutex::new(Life::Running),
            exit_code: Mutex::new(None),
            reason: Mutex::new(None),
            active: AtomicU64::new(ACTIVE_UNKNOWN),
            stop: AtomicBool::new(false),
            finished: AtomicBool::new(false),
            turn_cancel_armed: AtomicBool::new(true),
            lifetime_enforced: AtomicBool::new(true),
            stdout: Arc::new(Mutex::new(Capture::default())),
            stderr: Arc::new(Mutex::new(Capture::default())),
        })
    }

    fn turn_cancel_armed(&self) -> bool {
        self.turn_cancel_armed.load(Ordering::SeqCst)
    }

    fn arm_turn_cancel(&self, armed: bool) {
        self.turn_cancel_armed.store(armed, Ordering::SeqCst);
    }

    fn lifetime_enforced(&self) -> bool {
        self.lifetime_enforced.load(Ordering::SeqCst)
    }

    fn enforce_lifetime(&self, enforced: bool) {
        self.lifetime_enforced.store(enforced, Ordering::SeqCst);
    }

    fn life(&self) -> Life {
        *lock(&self.life)
    }

    fn set_life(&self, life: Life) {
        *lock(&self.life) = life;
    }

    fn stop_because(&self, reason: &str) {
        *lock(&self.reason) = Some(reason.to_string());
        self.stop.store(true, Ordering::SeqCst);
    }

    fn stopping(&self) -> bool {
        self.stop.load(Ordering::SeqCst)
    }

    fn active(&self) -> u64 {
        self.active.load(Ordering::SeqCst)
    }
}

/// A lock whose poisoning is not a separate failure: a poisoned mutex here means another thread
/// panicked, and an answer still has to be produced.
fn lock<T>(cell: &Mutex<T>) -> MutexGuard<'_, T> {
    cell.lock().unwrap_or_else(|error| error.into_inner())
}

/// The mutable half of one entry's ownership, under the control lock.
struct Control {
    scope: OwnerScope,
    revision: u64,
    retained_at: Option<String>,
    /// The durable record of the last control decision about this process.
    action_event: Option<String>,
    /// The durable record of the stop, when one was decided.
    stop_event: Option<String>,
}

impl Control {
    fn new() -> Control {
        Control {
            scope: OwnerScope::Turn,
            revision: 1,
            retained_at: None,
            action_event: None,
            stop_event: None,
        }
    }
}

/// One registered process.
struct Entry {
    task_id: String,
    turn: Option<String>,
    owner: pet_kernel::Identity,
    program: String,
    args: Vec<String>,
    cwd: String,
    /// What the caller wrote, and what was actually resolved and run — two facts, because a
    /// name lookup is exactly where "the approved command" and "the running command" differ.
    resolved: String,
    pid: u32,
    started_at: String,
    started_ms: u128,
    lifetime_ms: u64,
    /// Whether the lifetime came from the caller's own `lifetimeMs`. An explicit deadline is
    /// the one a retain does not lift.
    explicit_lifetime: bool,
    /// The deadline in force when it is an explicit one.
    deadline_at: Option<String>,
    /// Whether the model asked the page to offer "keep running". It is a request, not a grant.
    keep_alive_requested: bool,
    control: Mutex<Control>,
    shared: Arc<Shared>,
}

impl Entry {
    fn age_ms(&self) -> u64 {
        u64::try_from(pet_kernel::time::now_epoch_millis().saturating_sub(self.started_ms))
            .unwrap_or(0)
    }

    fn deadline_scope(&self) -> &'static str {
        if self.deadline_at.is_some() {
            "explicit"
        } else {
            "session_end"
        }
    }
}

#[derive(Default)]
struct Inner {
    next: u64,
    entries: BTreeMap<String, Arc<Entry>>,
}

/// What one `exec.start` asks the supervisor thread to run.
#[derive(Clone)]
struct SpawnSpec {
    program: String,
    resolved: String,
    args: Vec<String>,
    cwd: String,
    turn: Option<String>,
    owner: pet_kernel::Identity,
    lifetime_ms: u64,
    explicit_lifetime: bool,
    keep_alive_requested: bool,
}

/// Why a start did not become a registered process.
struct StartFailure {
    class: ErrorClass,
    summary: String,
}

impl StartFailure {
    fn external(summary: String) -> StartFailure {
        StartFailure {
            class: ErrorClass::ExternalError,
            summary,
        }
    }
}

/// How long `exec.start` waits for the supervisor thread to report a pid.
///
/// A spawn is microseconds; this bound exists so a machine that cannot create a process at all
/// fails the call instead of hanging it.
const SPAWN_CONFIRM: Duration = Duration::from_secs(30);

/// Every background process this deployment owns.
///
/// One instance per tool registry. The harness hands the same instance back on a rebuild, so a
/// settings change does not silently abandon — and thereby kill — what is already running.
#[derive(Default)]
pub struct BackgroundProcesses {
    inner: Mutex<Inner>,
    blobs: Mutex<Option<Arc<dyn crate::output_blob::OutputBlob>>>,
    retention: Mutex<Option<Arc<dyn RetentionLog>>>,
    /// The one lock every decision about a registered process is taken under: a retain, a stop
    /// and the turn-end settlement are serialized against each other, so two of them cannot
    /// each believe they decided the same process.
    control: Mutex<()>,
}

impl BackgroundProcesses {
    pub fn new() -> BackgroundProcesses {
        BackgroundProcesses::default()
    }

    pub fn set_output_blob(&self, blobs: Arc<dyn crate::output_blob::OutputBlob>) {
        *lock(&self.blobs) = Some(blobs);
    }

    /// Where the control records are written: one durable line per retain/stop, before the
    /// answer that reports it.
    pub fn set_retention_log(&self, log: Arc<dyn RetentionLog>) {
        *lock(&self.retention) = Some(log);
    }

    /// Spawns the program on its own thread, registers it, and returns the entry.
    ///
    /// The thread is not an optimisation: the process outlives the tool call, so *something*
    /// has to watch it, and that something also owns the job object. A process started on the
    /// caller's thread would be supervising itself into a call that is supposed to return at
    /// once — which is the shape `exec.run` already had.
    fn start(&self, spec: SpawnSpec, cancel: CancelToken) -> Result<Arc<Entry>, StartFailure> {
        let shared = Shared::new();
        let (sender, receiver) = std::sync::mpsc::sync_channel::<Result<u32, StartFailure>>(1);
        let for_thread = spec.clone();
        let thread_shared = Arc::clone(&shared);
        let blobs = lock(&self.blobs).clone();
        std::thread::spawn(move || {
            supervise_spawn(for_thread, thread_shared, cancel, sender, blobs);
        });
        let pid = match receiver.recv_timeout(SPAWN_CONFIRM) {
            Ok(Ok(pid)) => pid,
            Ok(Err(failure)) => return Err(failure),
            Err(_) => {
                // Nothing confirmed the pid. Whatever the thread started must not be left
                // running under an id nobody holds.
                shared.stop_because("the start could not be confirmed");
                return Err(StartFailure {
                    class: ErrorClass::InternalError,
                    summary: format!(
                        "the start was not confirmed within {} ms, so it is being stopped and no task id was handed out",
                        SPAWN_CONFIRM.as_millis()
                    ),
                });
            }
        };
        let task_id = {
            let mut inner = lock(&self.inner);
            inner.next += 1;
            format!("bg-{}", inner.next)
        };
        let started_ms = pet_kernel::time::now_epoch_millis();
        let deadline_at = if spec.explicit_lifetime {
            Some(pet_kernel::time::format_rfc3339_millis(
                started_ms.saturating_add(u128::from(spec.lifetime_ms)),
            ))
        } else {
            None
        };
        let entry = Arc::new(Entry {
            task_id: task_id.clone(),
            turn: spec.turn,
            owner: spec.owner,
            program: spec.program,
            resolved: spec.resolved,
            args: spec.args,
            cwd: spec.cwd,
            pid,
            started_at: pet_kernel::time::now_rfc3339_millis(),
            started_ms,
            lifetime_ms: spec.lifetime_ms,
            explicit_lifetime: spec.explicit_lifetime,
            deadline_at,
            keep_alive_requested: spec.keep_alive_requested,
            control: Mutex::new(Control::new()),
            shared,
        });
        lock(&self.inner)
            .entries
            .insert(task_id, Arc::clone(&entry));
        Ok(entry)
    }

    /// The ones still running, for the ceiling.
    fn running(&self) -> Vec<Arc<Entry>> {
        self.snapshot()
            .into_iter()
            .filter(|entry| entry.shared.life() == Life::Running)
            .collect()
    }

    /// Stops what an *earlier* turn of this same session left behind, and names what it stopped.
    ///
    /// Two things are deliberately out of reach here, because they belong to somebody else:
    /// a process the user retained (its owner is the session now, not a turn), and a process
    /// another session started (this deployment holds it, this session does not own it).
    fn reclaim_other_turns(&self, identity: &pet_kernel::Identity) -> Vec<String> {
        let mut stopped = Vec::new();
        let _gate = lock(&self.control);
        for entry in self.snapshot() {
            if entry.shared.life() != Life::Running {
                continue;
            }
            if entry.owner.session_id != identity.session_id
                || entry.owner.profile_id != identity.profile_id
            {
                continue;
            }
            if entry.turn.as_deref() == identity.turn_id.as_deref() {
                continue;
            }
            let scope = lock(&entry.control).scope;
            if scope == OwnerScope::Session {
                continue;
            }
            entry.shared.stop_because("its turn is over");
            stopped.push(entry.task_id.clone());
        }
        stopped
    }

    /// Retains one running process until the user stops it, the session ends or the product
    /// exits. Idempotent: a second retain in the same session is not a second act.
    ///
    /// The order inside this function is the contract. The control lock is taken first, so a
    /// retain and a turn-end settlement cannot both decide the same process. The cancel token is
    /// disarmed before the durable record is written, so the process cannot die of its *turn*
    /// while the record says it was retained; if the record cannot be written, the token is
    /// armed again and nothing is claimed.
    pub fn retain(
        &self,
        task_id: &str,
        actor: &pet_kernel::Identity,
        expected_revision: Option<u64>,
    ) -> Result<ControlAnswer, ControlRefusal> {
        let _gate = lock(&self.control);
        let entry = self.owned(task_id, actor)?;
        let mut control = lock(&entry.control);
        check_revision(task_id, expected_revision, control.revision)?;
        // A process that is no longer running cannot be kept running, whether or not it was
        // already retained: "already done" would be a receipt for a service that is gone.
        if entry.shared.stopping() || entry.shared.life() != Life::Running {
            return Err(ControlRefusal::NotRetainable {
                task_id: task_id.to_string(),
                state: entry.shared.life().label(),
                stop_reason: lock(&entry.shared.reason).clone(),
            });
        }
        if control.scope == OwnerScope::Session {
            return Ok(answer(&entry, &control, true));
        }
        // The turn must lose its grip *before* the record says it lost it, or a cancel landing
        // in between would kill a process the record calls retained.
        entry.shared.arm_turn_cancel(false);
        let lift_lifetime = !entry.explicit_lifetime;
        if lift_lifetime {
            entry.shared.enforce_lifetime(false);
        }
        let revision = control.revision + 1;
        let retained_at = pet_kernel::time::now_rfc3339_millis();
        let record = RetentionRecord {
            kind: "retain",
            task_id: entry.task_id.clone(),
            program: entry.program.clone(),
            scope: OwnerScope::Session.label(),
            previous_scope: control.scope.label(),
            owner_session_id: entry.owner.session_id.clone(),
            owner_turn_id: entry.turn.clone(),
            revision,
            creation_identity: entry.owner.clone(),
            actor: actor.clone(),
            retained_at: Some(retained_at.clone()),
            deadline_at: entry.deadline_at.clone(),
            deadline_scope: entry.deadline_scope(),
            still_running: true,
        };
        let event = match self.record(&record) {
            Ok(event) => event,
            Err(error) => {
                // Nothing was decided: give the turn its grip back and answer with the failure.
                entry.shared.arm_turn_cancel(true);
                if lift_lifetime {
                    entry.shared.enforce_lifetime(true);
                }
                return Err(ControlRefusal::NotRecorded {
                    task_id: task_id.to_string(),
                    error,
                });
            }
        };
        control.scope = OwnerScope::Session;
        control.revision = revision;
        control.retained_at = Some(retained_at);
        control.action_event = Some(event);
        Ok(answer(&entry, &control, false))
    }

    /// Stops one process from the host's view: the durable record first, then the signal, then
    /// the proof from the supervisor. Idempotent: repeating it answers the same receipt.
    pub fn stop_task(
        &self,
        task_id: &str,
        actor: &pet_kernel::Identity,
        expected_revision: Option<u64>,
        reason: &str,
    ) -> Result<ControlAnswer, ControlRefusal> {
        let was_running;
        {
            let _gate = lock(&self.control);
            let entry = self.owned(task_id, actor)?;
            let mut control = lock(&entry.control);
            check_revision(task_id, expected_revision, control.revision)?;
            // A stop decision that already exists is the answer: repeating it is not a second
            // act, whichever path took the first one (this port or the model's `exec.stop`).
            if control.stop_event.is_some() {
                return Ok(answer(&entry, &control, true));
            }
            was_running = entry.shared.life() == Life::Running;
            let revision = control.revision + 1;
            let record = RetentionRecord {
                kind: "stop",
                task_id: entry.task_id.clone(),
                program: entry.program.clone(),
                scope: control.scope.label(),
                previous_scope: control.scope.label(),
                owner_session_id: entry.owner.session_id.clone(),
                owner_turn_id: entry.turn.clone(),
                revision,
                creation_identity: entry.owner.clone(),
                actor: actor.clone(),
                retained_at: control.retained_at.clone(),
                deadline_at: entry.deadline_at.clone(),
                deadline_scope: entry.deadline_scope(),
                still_running: was_running,
            };
            let event = self
                .record(&record)
                .map_err(|error| ControlRefusal::NotRecorded {
                    task_id: task_id.to_string(),
                    error,
                })?;
            control.revision = revision;
            control.stop_event = Some(event.clone());
            control.action_event = Some(event);
            entry.shared.stop_because(reason);
        }
        let deadline = Instant::now() + STOP_CONFIRM;
        while was_running && Instant::now() < deadline {
            let entry = self.get(task_id).expect("the entry is registered");
            if entry.shared.life() != Life::Running {
                break;
            }
            std::thread::sleep(POLL_INTERVAL);
        }
        let entry = self.get(task_id).expect("the entry is registered");
        let control = lock(&entry.control);
        Ok(answer(&entry, &control, false))
    }

    /// Stops everything one session still owns, and answers what it had to stop.
    ///
    /// This is the "session is over" edge: a retained service has no owner left at that point,
    /// and leaving it running would be the wild process the whole module exists to avoid.
    pub async fn stop_session(&self, identity: &pet_kernel::Identity) -> Vec<String> {
        let actor = identity.clone();
        let owned: Vec<String> = self
            .snapshot()
            .into_iter()
            .filter(|entry| {
                entry.owner.session_id == identity.session_id
                    && entry.owner.profile_id == identity.profile_id
                    && entry.shared.life() == Life::Running
            })
            .map(|entry| entry.task_id.clone())
            .collect();
        for task_id in &owned {
            let _ = self.stop_task(task_id, &actor, None, "its session ended");
        }
        owned
    }

    /// Every process this deployment holds, as the host's view answers it.
    ///
    /// Scoped to the caller's session on purpose: a page in one session cannot keep or stop
    /// another session's service, and it should not be told what that service is either.
    pub fn services(&self, viewer: &pet_kernel::Identity) -> Value {
        let entries: Vec<Arc<Entry>> = self
            .snapshot()
            .into_iter()
            .filter(|entry| {
                entry.owner.session_id == viewer.session_id
                    && entry.owner.profile_id == viewer.profile_id
            })
            .collect();
        let views: Vec<Value> = entries
            .iter()
            .map(|entry| entry_view(entry, Some(viewer)))
            .collect();
        let running = entries
            .iter()
            .filter(|entry| entry.shared.life() == Life::Running)
            .count();
        json!({
            "kind": "backgroundList",
            "ownerSessionId": viewer.session_id,
            "processes": views,
            "runningCount": running,
            // The turn's quiescence and the deployment's are different facts: a retained
            // service keeps running after the turn that started it is over, and this field is
            // where that shows instead of being written off as "nothing is running".
            "quiescent": running == 0,
            "captureLimitBytes": BACKGROUND_CAPTURE_BYTES,
            "chunkBytes": BACKGROUND_LOG_CHUNK_BYTES,
            "maxProcesses": MAX_BACKGROUND_PROCESSES,
        })
    }

    /// One process as the host's view answers it.
    pub fn service(
        &self,
        task_id: &str,
        viewer: &pet_kernel::Identity,
    ) -> Result<Value, ControlRefusal> {
        let entry = self.owned(task_id, viewer)?;
        Ok(entry_view(&entry, Some(viewer)))
    }

    /// The one entry this session owns, or the refusal that says why it is not ours to touch.
    fn owned(
        &self,
        task_id: &str,
        actor: &pet_kernel::Identity,
    ) -> Result<Arc<Entry>, ControlRefusal> {
        let Some(entry) = self.get(task_id) else {
            let running: Vec<String> = self
                .snapshot()
                .into_iter()
                .filter(|entry| {
                    entry.owner.session_id == actor.session_id
                        && entry.shared.life() == Life::Running
                })
                .map(|entry| entry.task_id.clone())
                .collect();
            return Err(ControlRefusal::UnknownTask {
                task_id: task_id.to_string(),
                running,
            });
        };
        if entry.owner.session_id != actor.session_id || entry.owner.profile_id != actor.profile_id
        {
            return Err(ControlRefusal::NotOwner {
                task_id: task_id.to_string(),
                owner_session_id: entry.owner.session_id.clone(),
            });
        }
        Ok(entry)
    }

    /// Writes one control record. No record means no decision: this is the gate the durable
    /// store owns, and a deployment without a log refuses to retain rather than forgetting.
    fn record(&self, record: &RetentionRecord) -> Result<String, String> {
        let log = lock(&self.retention).clone();
        match log {
            Some(log) => log.record(record),
            None => Err(
                "this deployment has no control log, so a decision could not be written \
                         down"
                    .to_string(),
            ),
        }
    }

    fn snapshot(&self) -> Vec<Arc<Entry>> {
        lock(&self.inner).entries.values().cloned().collect()
    }

    fn get(&self, task_id: &str) -> Option<Arc<Entry>> {
        lock(&self.inner).entries.get(task_id).cloned()
    }
}

/// The revision check one control call performs: a caller that names a revision is telling this
/// registry which state it read, and a newer state is not silently overwritten.
fn check_revision(
    task_id: &str,
    expected: Option<u64>,
    current: u64,
) -> Result<(), ControlRefusal> {
    match expected {
        None => Ok(()),
        Some(expected) if expected == current => Ok(()),
        Some(expected) => Err(ControlRefusal::RevisionConflict {
            task_id: task_id.to_string(),
            expected,
            current,
        }),
    }
}

fn answer(entry: &Arc<Entry>, control: &Control, duplicate: bool) -> ControlAnswer {
    let active = entry.shared.active();
    ControlAnswer {
        task_id: entry.task_id.clone(),
        scope: control.scope,
        owner_session_id: entry.owner.session_id.clone(),
        revision: control.revision,
        state: entry.shared.life().label(),
        stop_reason: lock(&entry.shared.reason).clone(),
        active_processes: if active == ACTIVE_UNKNOWN {
            None
        } else {
            Some(active)
        },
        duplicate,
        retained_at: control.retained_at.clone(),
        deadline_at: entry.deadline_at.clone(),
        deadline_scope: entry.deadline_scope(),
        user_action_event: control.action_event.clone(),
    }
}

impl Drop for BackgroundProcesses {
    fn drop(&mut self) {
        // The job object is created with kill-on-close, so the supervisor terminating its tree
        // is what kills the process. Signalling every flag is what gets those threads to do it
        // before this handle disappears.
        for entry in lock(&self.inner).entries.values() {
            entry.shared.stop_because("the tool registry is going away");
        }
    }
}

/// Runs the supervisor for one child, on its own thread.
///
/// The state machine, in order: the turn was cancelled → someone asked to stop → the process
/// itself exited → its lifetime ran out. Each has its own sentence, so the answer can say which
/// one happened instead of collapsing them into "gone".
fn supervise_spawn(
    spec: SpawnSpec,
    shared: Arc<Shared>,
    cancel: CancelToken,
    sender: std::sync::mpsc::SyncSender<Result<u32, StartFailure>>,
    blobs: Option<Arc<dyn crate::output_blob::OutputBlob>>,
) {
    // The tree is created before the spawn and the child is created suspended, so there is no
    // window in which it — or anything it starts — runs outside the container a kill reaches.
    let (mut tree, tree_unavailable) = ProcessTree::new();
    let mut command = crate::spawn_command(&spec.program, &spec.args, &spec.cwd);
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            let _ = sender.send(Err(StartFailure::external(format!(
                "spawn failed: {error}"
            ))));
            return;
        }
    };
    let attached = tree.attach(&child);
    let tree_problem = match attached {
        Ok(crate::process_tree::Attached::InJob) => tree_unavailable,
        Ok(crate::process_tree::Attached::WithoutJob(reason)) => {
            Some(tree_unavailable.unwrap_or(reason))
        }
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            let _ = sender.send(Err(StartFailure::external(format!(
                "{error}; nothing was left running"
            ))));
            return;
        }
    };
    if let Some(reason) = &tree_problem {
        *lock(&shared.reason) = None;
        // The fact travels in the entry's own answer; keeping it out of `stopReason` matters,
        // because "the tree cannot be enumerated" is not why the process stopped.
        let _ = reason;
    }
    if sender.send(Ok(child.id())).is_err() {
        // Nobody is waiting for this process any more: the call that asked for it is gone.
        shared.stop_because("the call that started it never returned");
    }
    supervise_child(child, tree, shared, cancel, spec, blobs);
}

/// The supervisor body: one bounded loop, then one bounded drain.
///
/// The state machine, in order: the turn was cancelled → someone asked to stop → the process
/// itself exited → its lifetime ran out. Each has its own sentence, so the answer can say which
/// one happened instead of collapsing them into "gone".
fn supervise_child(
    mut child: Child,
    tree: ProcessTree,
    shared: Arc<Shared>,
    cancel: CancelToken,
    spec: SpawnSpec,
    blobs: Option<Arc<dyn crate::output_blob::OutputBlob>>,
) {
    let lifetime_ms = spec.lifetime_ms;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    if let Some(pipe) = stdout {
        // The reader is detached on purpose: a grandchild holding the write end must not be
        // able to wedge the supervisor, and the capture is bounded either way.
        spawn_reader(
            pipe,
            Arc::clone(&shared.stdout),
            blobs.clone(),
            spec.owner.clone(),
            "stdout",
        );
    }
    if let Some(pipe) = stderr {
        spawn_reader(
            pipe,
            Arc::clone(&shared.stderr),
            blobs,
            spec.owner,
            "stderr",
        );
    }
    let started_at = Instant::now();
    let lifetime = Duration::from_millis(lifetime_ms);
    let mut exit_code: Option<i64> = None;
    loop {
        // Both signals are re-read every pass, because the user can retire either one while
        // the process runs: retaining disarms the turn's token, and retaining with no explicit
        // deadline lifts the lifetime. A signal that is no longer armed is a signal this
        // process is not subject to any more.
        if shared.turn_cancel_armed() && cancel.is_cancelled() {
            shared.stop_because("the turn was cancelled");
        } else if shared.lifetime_enforced() && started_at.elapsed() >= lifetime {
            shared.stop_because(&format!("its {lifetime_ms} ms lifetime ran out"));
        }
        if shared.stopping() {
            if tree.job_assigned() {
                let _ = tree.terminate();
            }
            let _ = child.kill();
            let _ = child.wait();
            shared.set_life(Life::Stopped);
            break;
        }
        shared.active.store(
            tree.active().map_or(ACTIVE_UNKNOWN, u64::from),
            Ordering::SeqCst,
        );
        match child.try_wait() {
            Ok(Some(status)) => {
                exit_code = status.code().map(i64::from);
                shared.set_life(Life::Exited);
                break;
            }
            Ok(None) => {}
            Err(_) => {
                // The child cannot be asked any more. Saying "unknown" is the only honest
                // answer; guessing either way would be a claim about a process nobody can see.
                shared.set_life(Life::Unknown);
                break;
            }
        }
        std::thread::sleep(POLL_INTERVAL);
    }
    // A program that exited can still have left something running (`exec.run` stops those too).
    if let Some(active) = tree.active() {
        if active > 0 {
            let _ = tree.terminate();
        }
    }
    let active = tree.wait_empty().or_else(|| tree.active());
    shared
        .active
        .store(active.map_or(ACTIVE_UNKNOWN, u64::from), Ordering::SeqCst);
    *lock(&shared.exit_code) = exit_code;
    shared.finished.store(true, Ordering::SeqCst);
}

/// A reader thread: copies a pipe into a bounded capture, and lands the raw stream in ordered
/// chunks as it goes.
///
/// The two halves have different jobs. The capture is the *preview*: bounded at 1 MiB, with the
/// bytes it dropped counted rather than hidden. The chunks are the *log*: every byte of the
/// stream, in order, each one a real blob reference with the offset it starts at, written while
/// the process is still running. That is why they exist — a page that reopens while the service
/// runs can page the log byte for byte instead of reading a preview and calling it the log.
struct LogReader<R> {
    pipe: R,
    capture: SharedCapture,
    blobs: Option<Arc<dyn crate::output_blob::OutputBlob>>,
    identity: pet_kernel::Identity,
    stream: &'static str,
    /// Bytes of the current chunk that have not been written yet.
    pending: Vec<u8>,
    /// Where the next chunk starts in the stream.
    offset: u64,
    sequence: u64,
    eof: bool,
}

impl<R: Read> LogReader<R> {
    fn absorb(&mut self, chunk: &[u8]) {
        if self.blobs.is_none() {
            // Without a blob port there is nowhere to land a chunk: the preview is all this
            // deployment has, and `chunks` stays empty rather than claiming refs that do not
            // exist.
            return;
        }
        self.pending.extend_from_slice(chunk);
        while self.pending.len() >= BACKGROUND_LOG_CHUNK_BYTES {
            let rest = self.pending.split_off(BACKGROUND_LOG_CHUNK_BYTES);
            let bytes = std::mem::replace(&mut self.pending, rest);
            self.flush(bytes);
        }
    }

    fn flush(&mut self, bytes: Vec<u8>) {
        if bytes.is_empty() || self.blobs.is_none() {
            return;
        }
        let blobs = self.blobs.clone().expect("checked");
        let length = bytes.len() as u64;
        let written = blobs.write_chunk(
            &self.identity,
            self.stream,
            self.sequence,
            self.offset,
            &bytes,
        );
        let chunk = match written {
            Ok(blob) => LogChunk {
                sequence: self.sequence,
                offset: self.offset,
                length,
                blob: Some(blob),
                error: None,
            },
            Err(error) => LogChunk {
                sequence: self.sequence,
                offset: self.offset,
                length,
                blob: None,
                error: Some(error),
            },
        };
        lock(&self.capture).chunks.push(chunk);
        self.sequence += 1;
        self.offset += length;
    }
}

impl<R: Read> Read for LogReader<R> {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        let read = self.pipe.read(buffer)?;
        self.eof = read == 0;
        if read == 0 {
            return Ok(0);
        }
        lock(&self.capture).push(&buffer[..read]);
        self.absorb(&buffer[..read]);
        Ok(read)
    }
}

fn spawn_reader<R: Read + Send + 'static>(
    pipe: R,
    capture: SharedCapture,
    blobs: Option<Arc<dyn crate::output_blob::OutputBlob>>,
    identity: pet_kernel::Identity,
    stream: &'static str,
) {
    std::thread::spawn(move || {
        let mut reader = LogReader {
            pipe,
            capture: capture.clone(),
            blobs,
            identity,
            stream,
            pending: Vec::with_capacity(BACKGROUND_LOG_CHUNK_BYTES),
            offset: 0,
            sequence: 0,
            eof: false,
        };
        let result = match reader.blobs.clone() {
            // The same pass feeds the preview, the chunks and the complete stream reference: the
            // blobs port consumes this reader, and this reader is what writes the chunks.
            Some(blobs) => {
                let identity = reader.identity.clone();
                blobs.write_stream(&identity, stream, &mut reader).map(Some)
            }
            None => std::io::copy(&mut reader, &mut std::io::sink())
                .map(|_| None)
                .map_err(|error| error.to_string()),
        };
        if result.is_err() {
            let _ = std::io::copy(&mut reader, &mut std::io::sink());
        }
        // The tail chunk is not a chunk until the stream ended: writing it here keeps the
        // sequence ordered and makes the last entry the short one.
        let tail = std::mem::take(&mut reader.pending);
        reader.flush(tail);
        let mut capture = lock(&capture);
        capture.complete = reader.eof;
        match result {
            Ok(blob) => capture.blob = blob,
            Err(error) => capture.error = Some(error),
        }
    });
}

// ---------------------------------------------------------------------------
// shared answer pieces
// ---------------------------------------------------------------------------

fn failed(execution: ToolExecution) -> ToolExecution {
    ToolExecution {
        execution_quiescent: true,
        side_effect_started: false,
        ..execution
    }
}

/// An answer built by `succeeded` and then adjusted: the digest has to describe the output the
/// answer actually carries, so it is never written by hand here.
fn started_execution(
    outcome: Outcome,
    class: Option<ErrorClass>,
    summary: String,
) -> ToolExecution {
    let mut execution = ToolExecution::succeeded(summary, Vec::new());
    execution.outcome = outcome;
    execution.error_class = class;
    execution.side_effect_started = false;
    execution
}

fn refuses(class: ErrorClass, summary: String) -> ToolExecution {
    failed(started_execution(Outcome::Failed, Some(class), summary))
}

fn entry_view(entry: &Entry, viewer: Option<&pet_kernel::Identity>) -> Value {
    let turn = viewer.and_then(|identity| identity.turn_id.as_deref());
    let control = lock(&entry.control);
    let stdout = lock(&entry.shared.stdout);
    let stderr = lock(&entry.shared.stderr);
    let active = entry.shared.active();
    json!({
        "taskId": entry.task_id,
        "state": entry.shared.life().label(),
        "stopReason": *lock(&entry.shared.reason),
        "ownedByThisTurn": control.scope == OwnerScope::Turn && entry.turn.as_deref() == turn,
        "turnId": entry.turn,
        // Who holds it, and the revision of that holding: a page that offers "stop" names the
        // revision it read, so a decision taken from a stale view is refused instead of applied.
        "ownerScope": control.scope.label(),
        "ownerSessionId": entry.owner.session_id,
        "revision": control.revision,
        "retainedAt": control.retained_at,
        "userActionEventRef": control.action_event,
        "deadlineAt": entry.deadline_at,
        "deadlineScope": entry.deadline_scope(),
        // Whether each signal still reaches this process. Both are facts a page needs: after a
        // retain the turn's cancel and the implicit lifetime are no longer armed, and saying so
        // is how "kept running" stops meaning "killed by a timer nobody can see".
        "lifetimeEnforced": entry.shared.lifetime_enforced(),
        "cancelArmed": entry.shared.turn_cancel_armed(),
        "keepAlive": {
            "requested": entry.keep_alive_requested,
            "granted": control.scope == OwnerScope::Session,
            "grantSource": if control.scope == OwnerScope::Session { "user" } else { "none" },
            "note": "the model can ask for the choice to be offered; only the user can keep a \
                     service running past its turn",
        },
        "pid": entry.pid,
        "program": entry.program,
        "resolvedExecutable": entry.resolved,
        "args": entry.args,
        "cwd": entry.cwd,
        "startedAt": entry.started_at,
        "ageMs": entry.age_ms(),
        "lifetimeMs": entry.lifetime_ms,
        "exitCode": *lock(&entry.shared.exit_code),
        // `null` is not zero: a tree the platform cannot enumerate is unknown, not empty.
        "activeProcesses": if active == ACTIVE_UNKNOWN { Value::Null } else { json!(active) },
        "stdout": stdout.to_value("stdout"),
        "stderr": stderr.to_value("stderr"),
    })
}

fn entry_line(entry: &Entry, turn: Option<&str>) -> String {
    let active = match entry.shared.active() {
        ACTIVE_UNKNOWN => "tree unknown".to_string(),
        count => format!("{count} process(es) in its tree"),
    };
    let scope = lock(&entry.control).scope;
    let owner = if scope == OwnerScope::Session {
        ", kept running by the user".to_string()
    } else if entry.turn.as_deref() == turn {
        String::new()
    } else {
        format!(
            ", left by turn {}",
            entry.turn.as_deref().unwrap_or("(none)")
        )
    };
    format!(
        "{}: {} ({}) pid {}, {active}{owner}",
        entry.task_id,
        entry.shared.life().label(),
        entry.program,
        entry.pid
    )
}

/// The running processes of one session, for a refusal that names what the caller can act on.
fn running_ids(processes: &BackgroundProcesses, identity: &pet_kernel::Identity) -> Vec<String> {
    processes
        .running()
        .into_iter()
        .filter(|entry| {
            entry.owner.session_id == identity.session_id
                && entry.owner.profile_id == identity.profile_id
        })
        .map(|entry| format!("{} ({})", entry.task_id, entry.program))
        .collect()
}

/// The `keepAlive` argument, read strictly.
///
/// `"request"` is the only accepted value, and what it means is a request for the *page* to
/// offer the choice. It grants nothing: a model that could grant itself session ownership would
/// be a model that decides how long a process on this machine lives.
fn keep_alive_argument(arguments: &Value) -> Result<bool, ToolError> {
    match arguments.get("keepAlive") {
        None | Some(Value::Null) => Ok(false),
        Some(Value::String(value)) if value == "request" => Ok(true),
        Some(value) => Err(ToolError::invalid_input(format!(
            "keepAlive accepts only \"request\", and it is {value}. Asking asks the page to offer \
             \"keep running\"; it never keeps the process running by itself — that is the user's \
             decision, taken on the page"
        ))),
    }
}

/// The lifetime in force, and whether the caller named it.
fn lifetime_argument(arguments: &Value) -> Result<(u64, bool), ToolError> {
    match arguments.get("lifetimeMs") {
        None | Some(Value::Null) => Ok((BACKGROUND_LIFETIME_DEFAULT_MS, false)),
        Some(value) => match value.as_u64() {
            Some(ms) if (1..=BACKGROUND_LIFETIME_MAX_MS).contains(&ms) => Ok((ms, true)),
            _ => Err(ToolError::invalid_input(format!(
                "lifetimeMs must be a whole number of milliseconds between 1 and \
                 {BACKGROUND_LIFETIME_MAX_MS}; it is {value}. A value outside the range is \
                 refused rather than replaced by the default, so the lifetime the answer reports \
                 is the lifetime the call asked for"
            ))),
        },
    }
}

// ---------------------------------------------------------------------------
// exec.start
// ---------------------------------------------------------------------------

pub struct ExecStart {
    processes: Arc<BackgroundProcesses>,
}

impl ExecStart {
    pub fn new(processes: Arc<BackgroundProcesses>) -> ExecStart {
        ExecStart { processes }
    }
}

impl Tool for ExecStart {
    /// The turn's own settlement.
    ///
    /// Two facts, kept apart on purpose. Turn quiescence means *this turn's own execution* has
    /// drained, so a process the user retained is not this turn's work any more and is left
    /// alone — and, just as important, it is not reported as drained either. Nothing here says
    /// the machine is idle: `background.list` says what is still running.
    fn on_turn_end<'a>(&'a self, identity: &'a pet_kernel::Identity) -> BoxFut<'a, Vec<String>> {
        Box::pin(async move {
            let entries: Vec<_> = {
                let _gate = lock(&self.processes.control);
                let owned: Vec<_> = self
                    .processes
                    .snapshot()
                    .into_iter()
                    .filter(|entry| {
                        entry.owner.profile_id == identity.profile_id
                            && entry.owner.session_id == identity.session_id
                            && entry.owner.branch_id == identity.branch_id
                            && entry.owner.turn_id == identity.turn_id
                            && lock(&entry.control).scope == OwnerScope::Turn
                    })
                    .collect();
                for entry in &owned {
                    if entry.shared.life() == Life::Running {
                        entry.shared.stop_because("its turn ended");
                    }
                }
                owned
            };
            let deadline = Instant::now() + STOP_CONFIRM;
            while entries.iter().any(|entry| {
                !entry.shared.finished.load(Ordering::SeqCst)
                    || !lock(&entry.shared.stdout).complete
                    || !lock(&entry.shared.stderr).complete
            }) && Instant::now() < deadline
            {
                tokio::time::sleep(POLL_INTERVAL).await;
            }
            let mut pending = Vec::new();
            for entry in entries {
                if !entry.shared.finished.load(Ordering::SeqCst) || entry.shared.active() != 0 {
                    pending.push(format!(
                        "background process {} has not proven its tree quiescent",
                        entry.task_id
                    ));
                }
                for (stream, capture) in [
                    ("stdout", &entry.shared.stdout),
                    ("stderr", &entry.shared.stderr),
                ] {
                    let capture = lock(capture);
                    if !capture.complete || capture.error.is_some() {
                        pending.push(format!(
                            "background process {} {stream} output incomplete: {}",
                            entry.task_id,
                            capture
                                .error
                                .as_deref()
                                .unwrap_or("reader has not reached EOF")
                        ));
                    }
                }
            }
            pending
        })
    }

    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "exec.start".to_string(),
            implementation_version: EXEC_START_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::High,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 15_000,
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64,
            approval_requirement: ApprovalRequirement::Always,
            description: "Start one program with arguments (no shell composition) and keep it \
                          running in the background, then return a `taskId` for it. Use it for \
                          what cannot finish inside one answer: a local server to look at, a \
                          long build, a watcher. The process is owned by this turn: cancelling \
                          or ending the turn stops its whole process tree; a later turn's first `exec.start` \
                          stops anything an earlier turn left behind, and it is stopped \
                          anyway when its `lifetimeMs` runs out. A process that has to outlive \
                          the turn is the user's decision, not this call's: pass \
                          `keepAlive: \"request\"` and the page offers \"keep running\", which \
                          keeps it until the user stops it, the session ends or the product \
                          exits (and drops the implicit lifetime, while an explicit `lifetimeMs` \
                          still applies). Every guard `exec.run` has \
                          still applies — the arguments are read the same way, the workspace \
                          fence covers the directory and the locations the arguments name, and \
                          a search command aimed at a disk or at the user's home is refused \
                          with a pointer to fs.search/fs.glob. Read what it printed with \
                          exec.list or exec.stop: the capture is bounded at 1 MiB per stream and \
                          reports omitted preview bytes, while the whole stream is stored as \
                          ordered log chunks plus one complete blobRef. Not a sandbox: \
                          the program runs as your user."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["program"],
                "properties": {
                    "program": {
                        "type": "string",
                        "description": "The program to start. An interpreter needs a human \
                                        approval, exactly as it does for exec.run."
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "One element per argument, verbatim: nothing is split, \
                                        joined or dropped."
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Absolute directory to run in. Defaults to the turn's \
                                        workspace; a directory outside it is refused unless the \
                                        execution tier lets this machine be reached."
                    },
                    "lifetimeMs": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": BACKGROUND_LIFETIME_MAX_MS,
                        "description": format!(
                            "How long it may run before it is stopped, in milliseconds; default \
                             {BACKGROUND_LIFETIME_DEFAULT_MS}, at most \
                             {BACKGROUND_LIFETIME_MAX_MS}. A value outside the range is refused, \
                             not replaced by the default. An explicit value stays in force even \
                             if the user keeps the process running."
                        )
                    },
                    "keepAlive": {
                        "type": "string",
                        "enum": ["request"],
                        "description": "Ask the page to offer \"keep running\" for this process. \
                                        It is a request, not a grant: the process is still owned \
                                        by this turn until the user says otherwise, and this call \
                                        never extends a lifetime by itself."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let program = arguments
            .get("program")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("program must be a string"))?;
        // Read through the same function the execution reads it through, so a value the schema
        // accepts cannot reach the child as something else.
        let (args, _) = crate::exec_arguments(arguments, self.descriptor().timeout_ms)?;
        let cwd = crate::resolve_cwd(arguments, ctx)?;
        lifetime_argument(arguments)?;
        keep_alive_argument(arguments)?;
        if !ctx.outside_workspace {
            crate::exec_scope::refuse_outside_names(&crate::workspace_text(ctx), &cwd, &args)?;
        }
        if let Err(reason) = crate::heavy_search::refuse(program, &args, ctx) {
            return Err(ToolError::invalid_input(reason));
        }
        let resolved = crate::resolve_program(program);
        let mut opaque = Vec::new();
        for arg in &args {
            for marker in ["&&", "||", "|", ">", "<", "^", "%", "$(", "`", ";"] {
                if arg.contains(marker) {
                    opaque.push(marker.to_string());
                }
            }
        }
        let exec = crate::ExecShape {
            dialect: if cfg!(windows) { "cmd" } else { "bash" }.to_string(),
            program: program.to_string(),
            resolved_executable: resolved.clone(),
            opaque_constructs: opaque,
            cwd: Some(cwd),
        };
        let observation = pet_kernel::ports::TargetObservation {
            normalized: resolved
                .clone()
                .unwrap_or_else(|| "<unresolved>".to_string()),
            target_kind: TargetKind::Process,
            version_state: if resolved.is_some() {
                pet_kernel::event::VersionState::Present
            } else {
                pet_kernel::event::VersionState::Unknown
            },
            version: resolved.clone(),
            object_identity: resolved.clone(),
        };
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            observation,
            Some(exec),
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(exec) = &prepared.exec else {
            return Ok(RecheckOutcome::mismatch(
                pet_kernel::ports::MismatchClass::PathReplaced,
            ));
        };
        let now = crate::resolve_program(&exec.program);
        Ok(RecheckOutcome {
            matched: now.is_some() && now == exec.resolved_executable,
            mismatch_class: if now.is_some() {
                None
            } else {
                Some(pet_kernel::ports::MismatchClass::TargetRemoved)
            },
            observed_version: now,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(exec) = &prepared.exec else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no exec shape");
            };
            let Some(program) = &exec.resolved_executable else {
                return ToolExecution::not_started(
                    ErrorClass::NotFound,
                    "the program was not resolvable to an absolute path",
                );
            };
            let (args, _) = match crate::exec_arguments(&prepared.arguments, 30_000) {
                Ok(read) => read,
                Err(error) => return ToolExecution::not_started(error.class, &error.message),
            };
            let (lifetime_ms, explicit_lifetime) = match lifetime_argument(&prepared.arguments) {
                Ok(read) => read,
                Err(error) => return ToolExecution::not_started(error.class, &error.message),
            };
            let keep_alive_requested = match keep_alive_argument(&prepared.arguments) {
                Ok(requested) => requested,
                Err(error) => return ToolExecution::not_started(error.class, &error.message),
            };
            let cwd = match crate::resolve_cwd(&prepared.arguments, &ctx) {
                Ok(cwd) => cwd,
                Err(error) => return ToolExecution::not_started(error.class, &error.message),
            };
            if !ctx.outside_workspace {
                if let Err(error) = crate::exec_scope::refuse_outside_names(
                    &crate::workspace_text(&ctx),
                    &cwd,
                    &args,
                ) {
                    return ToolExecution::not_started(error.class, &error.message);
                }
            }
            let turn = ctx.identity.turn_id.clone();
            // What an earlier turn of this session left behind is stopped before a new one is
            // admitted: the ceiling below is about what this deployment holds, not about what it
            // can still reach. A service the user retained is not "left behind" — it has an
            // owner, and that owner is the session.
            let reclaimed = self.processes.reclaim_other_turns(&ctx.identity);
            let running = running_ids(&self.processes, &ctx.identity);
            if running.len() >= MAX_BACKGROUND_PROCESSES {
                return refuses(
                    ErrorClass::ResourceExhausted,
                    format!(
                        "there are already {MAX_BACKGROUND_PROCESSES} background processes \
                         running ({}); stop one with exec.stop first, or do this with exec.run \
                         if it can finish inside one answer",
                        running.join(", ")
                    ),
                );
            }
            let program = program.clone();
            let entry = match self.processes.start(
                SpawnSpec {
                    program: exec.program.clone(),
                    resolved: program.clone(),
                    args: args.clone(),
                    cwd: cwd.clone(),
                    turn: turn.clone(),
                    owner: ctx.identity.clone(),
                    lifetime_ms,
                    explicit_lifetime,
                    keep_alive_requested,
                },
                cancel.clone(),
            ) {
                Ok(entry) => entry,
                Err(failure) => return refuses(failure.class, failure.summary),
            };
            let deadline = if explicit_lifetime {
                format!("for at most {lifetime_ms} ms")
            } else {
                format!("for at most {lifetime_ms} ms unless the user keeps it running")
            };
            let mut execution = started_execution(
                Outcome::Succeeded,
                None,
                format!(
                    "started {}: {program} (pid {}) in {cwd}, owned by this turn {deadline}",
                    entry.task_id, entry.pid
                ),
            );
            if !reclaimed.is_empty() {
                execution.summary.push_str(&format!(
                    "; stopped {} process(es) an earlier turn left behind: {}",
                    reclaimed.len(),
                    reclaimed.join(", ")
                ));
            }
            execution.side_effect_started = true;
            let mut details = entry_view(&entry, Some(&ctx.identity));
            details["reclaimed"] = json!(reclaimed);
            execution.details = Some(details);
            execution
        })
    }
}

// ---------------------------------------------------------------------------
// exec.list
// ---------------------------------------------------------------------------

pub struct ExecList {
    processes: Arc<BackgroundProcesses>,
}

impl ExecList {
    pub fn new(processes: Arc<BackgroundProcesses>) -> ExecList {
        ExecList { processes }
    }
}

impl Tool for ExecList {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "exec.list".to_string(),
            implementation_version: EXEC_LIST_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES
                as u64,
            approval_requirement: ApprovalRequirement::None,
            description: "List the background processes this deployment holds: task id, state \
                          (running/exited/stopped/unknown), pid, the process count still in its \
                          tree, and the bounded capture of what it printed. `activeProcesses` \
                          is null when the tree cannot be enumerated — that is unknown, not \
                          zero. Reading changes nothing: this call stops no process, not even \
                          one an earlier turn left behind. `ownerScope` says whether a process \
                          is this turn's, an earlier turn's, or one the user kept running, and \
                          `stdout.chunks`/`stderr.chunks` are the whole stream as ordered blob \
                          references while the preview stays bounded."
                .to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let cwd = crate::workspace_text(ctx);
        let observation = pet_kernel::ports::TargetObservation {
            normalized: cwd.clone(),
            target_kind: TargetKind::Directory,
            version_state: pet_kernel::event::VersionState::Present,
            version: None,
            object_identity: Some(format!("dir:{cwd}")),
        };
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let turn = ctx.identity.turn_id.clone();
            // A read is a read: this used to reclaim an earlier turn's processes as a side
            // effect, which made "what is running?" a question that stopped things. Reclaiming
            // now happens where a new process is admitted (`exec.start`).
            let entries = self.processes.snapshot();
            let views: Vec<Value> = entries
                .iter()
                .map(|entry| entry_view(entry, Some(&ctx.identity)))
                .collect();
            let running = entries
                .iter()
                .filter(|entry| entry.shared.life() == Life::Running)
                .count();
            let summary = if views.is_empty() {
                "no background process is registered in this deployment".to_string()
            } else {
                let lines: Vec<String> = entries
                    .iter()
                    .map(|entry| entry_line(entry, turn.as_deref()))
                    .collect();
                format!(
                    "{} background process(es): {}",
                    views.len(),
                    lines.join("; ")
                )
            };
            let mut execution = started_execution(Outcome::Succeeded, None, summary);
            execution.details = Some(json!({
                "processes": views,
                "captureLimitBytes": BACKGROUND_CAPTURE_BYTES,
                "chunkBytes": BACKGROUND_LOG_CHUNK_BYTES,
                "maxProcesses": MAX_BACKGROUND_PROCESSES,
                // Turn quiescence and deployment quiescence are different facts: a retained
                // service keeps running after its turn is over, and this is where that shows.
                "runningCount": running,
                "quiescent": running == 0,
            }));
            execution
        })
    }
}

// ---------------------------------------------------------------------------
// exec.stop
// ---------------------------------------------------------------------------

pub struct ExecStop {
    processes: Arc<BackgroundProcesses>,
}

impl ExecStop {
    pub fn new(processes: Arc<BackgroundProcesses>) -> ExecStop {
        ExecStop { processes }
    }
}

impl Tool for ExecStop {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "exec.stop".to_string(),
            implementation_version: EXEC_STOP_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::High,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 15_000,
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES
                as u64,
            approval_requirement: ApprovalRequirement::Always,
            description: "Stop one background process by task id and report how it ended: the \
                          whole process tree is terminated, and the answer carries the count of \
                          processes that were still in it plus the bounded capture of what it \
                          printed. A process the user kept running is stopped the same way — \
                          keeping it running never makes it unstoppable. A task id this session \
                          does not hold is refused with the ids that are running — never \
                          silently treated as already stopped."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId"],
                "properties": {
                    "taskId": {
                        "type": "string",
                        "description": "The id exec.start returned, for example bg-1."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let task_id = arguments
            .get("taskId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("taskId must be a string"))?;
        if task_id.trim().is_empty() {
            return Err(ToolError::invalid_input(
                "taskId must name a process; an empty id names nothing",
            ));
        }
        let cwd = crate::workspace_text(ctx);
        let observation = pet_kernel::ports::TargetObservation {
            normalized: cwd.clone(),
            target_kind: TargetKind::Process,
            version_state: pet_kernel::event::VersionState::Present,
            version: None,
            object_identity: Some(format!("exec:{task_id}")),
        };
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let task_id = prepared
                .arguments
                .get("taskId")
                .and_then(|value| value.as_str())
                .unwrap_or_default()
                .to_string();
            let Some(entry) = self.processes.get(&task_id) else {
                let known = running_ids(&self.processes, &ctx.identity);
                let known = if known.is_empty() {
                    "none is running".to_string()
                } else {
                    format!("running: {}", known.join(", "))
                };
                return refuses(
                    ErrorClass::NotFound,
                    format!("there is no background process {task_id:?} ({known})"),
                );
            };
            // Stopping is a decision about an owned object, so it happens under the registry's
            // control lock: a retain racing this stop cannot both win, and the loser is told
            // which state it actually found.
            if entry.owner.session_id != ctx.identity.session_id
                || entry.owner.profile_id != ctx.identity.profile_id
            {
                return refuses(
                    ErrorClass::NotFound,
                    format!(
                        "background process {task_id} belongs to another session; this session \
                         cannot stop it"
                    ),
                );
            }
            let actor = ctx.identity.clone();
            let stopped = {
                // The signal and the record happen under the same lock every other decision
                // takes, so a retain racing this stop cannot both win.
                let _gate = lock(&self.processes.control);
                let was_running = entry.shared.life() == Life::Running;
                entry.shared.stop_because("exec.stop");
                // The stop is a user-visible act, so it is written down like one: a process the
                // user kept running and then stopped has to stay explainable after a restart.
                let mut control = lock(&entry.control);
                let record = RetentionRecord {
                    kind: "stop",
                    task_id: entry.task_id.clone(),
                    program: entry.program.clone(),
                    scope: control.scope.label(),
                    previous_scope: control.scope.label(),
                    owner_session_id: entry.owner.session_id.clone(),
                    owner_turn_id: entry.turn.clone(),
                    revision: control.revision + 1,
                    creation_identity: entry.owner.clone(),
                    actor,
                    retained_at: control.retained_at.clone(),
                    deadline_at: entry.deadline_at.clone(),
                    deadline_scope: entry.deadline_scope(),
                    still_running: was_running,
                };
                if let Ok(event) = self.processes.record(&record) {
                    control.revision += 1;
                    control.stop_event = Some(event.clone());
                    control.action_event = Some(event);
                }
                was_running
            };
            // The proof is the supervisor's, not this call's: it is the thread that terminates
            // the tree and asks the job how many processes are left.
            let deadline = Instant::now() + STOP_CONFIRM;
            while stopped && entry.shared.life() == Life::Running && Instant::now() < deadline {
                std::thread::sleep(POLL_INTERVAL);
            }
            let view = entry_view(&entry, Some(&ctx.identity));
            let mut execution = started_execution(
                Outcome::Succeeded,
                None,
                format!(
                    "{}: {}{}",
                    entry.task_id,
                    if stopped {
                        "stop requested"
                    } else {
                        "was not running"
                    },
                    match view.get("activeProcesses") {
                        Some(Value::Number(count)) => {
                            format!("; {count} process(es) remain in its tree")
                        }
                        _ => "; its tree cannot be enumerated on this platform".to_string(),
                    }
                ),
            );
            execution.details = Some(view);
            execution
        })
    }
}
