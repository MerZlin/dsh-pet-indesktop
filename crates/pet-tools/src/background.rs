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
//!   instead of listing a process nobody owns — but only what is still *turn*-owned, inside the
//!   same session **and branch**: a fork's sibling branch is somebody else's work;
//! - `exec.list` answers from the caller's branch lineage, not from the deployment's whole
//!   registry: facts written after a fork cut are invisible, a running service the user retained
//!   is expressed as a session service apart from branch history, and another session's
//!   processes are neither listed nor stopped;
//! - there is a ceiling on how many may run at once. There is no implicit wall-clock lifetime:
//!   a process lives while its owner does (turn cancel/end, session end, user stop, product
//!   exit). An explicit `lifetimeMs` is an absolute bound that stays in force after a retain;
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
//!
//! The registry holds the work that is live plus a bounded window of recent completions
//! ([`RECENT_COMPLETIONS_RETAINED`]). A finished run's details, status and log references are in
//! the branch facts and its bytes are read by offset from those references, so keeping the entry
//! would only make this table a growing second copy of the log — but the chunks a page was
//! watching exist nowhere else, which is why the window keeps them for a while after the run
//! ends. A run that still owes a terminal fact is never dropped: that obligation is the answer
//! recovery asks for.

use std::collections::{BTreeMap, BTreeSet};
use std::io::Read;
use std::process::Child;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, Weak};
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

/// How many finished runs stay in the resident table after their terminal fact settled.
///
/// A finished run's details, exit status and log references live in the branch facts, and its
/// bytes are readable by offset from the reference those facts carry — so the registry does not
/// need to keep the run at all to answer for it. What it keeps is a window, because a page that
/// just watched a process end reads its ordered chunks: those exist only here, and dropping them
/// the instant the terminal lands would turn "the log you were watching" into "a log reference".
/// The window is what bounds this table by recent completions instead of by history.
pub const RECENT_COMPLETIONS_RETAINED: usize = 16;

/// How many bytes of one stream land in one ordered log chunk.
///
/// The chunks are how a log that is still being written can be paged without pretending the
/// preview is the whole thing: each one is a real blob reference with the offset it starts at.
pub const BACKGROUND_LOG_CHUNK_BYTES: usize = 64 * 1024;

/// The largest explicit `lifetimeMs` one call may declare.
///
/// This is a sanity ceiling for the schema and timestamp arithmetic, not a policy about how
/// long a background process should live. Without an explicit `lifetimeMs` no wall-clock timer
/// is armed at all: the process belongs to its turn/session until that owner ends or the user
/// stops it.
pub const BACKGROUND_LIFETIME_MAX_MS: u64 = 7 * 24 * 60 * 60 * 1000;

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
///
/// Snapshot callers read fields under separate short locks and never nest `Shared` mutexes.
/// Existing capture-drain conditions may read `stderr` while holding `stdout`, in that order
/// only; no path may reverse that capture-lock order.
struct Shared {
    life: Mutex<Life>,
    exit_code: Mutex<Option<i64>>,
    reason: Mutex<Option<String>>,
    /// `ACTIVE_UNKNOWN` when the platform cannot enumerate a tree.
    active: AtomicU64,
    stop: AtomicBool,
    /// Whether this process's *execution* is over: the child is reaped, its tree is empty and
    /// its output readers have settled. It says nothing about the durable terminal, which can
    /// still be retrying against a store that refuses it.
    finished: AtomicBool,
    /// Whether a durable started fact exists for this run, so a terminal is owed.
    terminal_owed: AtomicBool,
    /// Whether that terminal fact is durable and published (or was never owed).
    terminal_settled: AtomicBool,
    /// Whether the turn's cancel token still reaches this process. Retaining disarms it, and
    /// the supervisor re-reads it every pass, so "retained" and "the turn was cancelled" cannot
    /// both decide the same process.
    turn_cancel_armed: AtomicBool,
    /// Whether a wall-clock lifetime is armed for this process. It is armed only for an
    /// explicit `lifetimeMs`; without one there is no timer to enforce, and the view says so.
    lifetime_enforced: AtomicBool,
    stdout: SharedCapture,
    stderr: SharedCapture,
    stdout_done: AtomicBool,
    stderr_done: AtomicBool,
    changes: Arc<BackgroundChange>,
}

impl Shared {
    fn new(lifetime_armed: bool, changes: Arc<BackgroundChange>) -> Arc<Shared> {
        Arc::new(Shared {
            life: Mutex::new(Life::Running),
            exit_code: Mutex::new(None),
            reason: Mutex::new(None),
            active: AtomicU64::new(ACTIVE_UNKNOWN),
            stop: AtomicBool::new(false),
            finished: AtomicBool::new(false),
            terminal_owed: AtomicBool::new(false),
            terminal_settled: AtomicBool::new(true),
            turn_cancel_armed: AtomicBool::new(true),
            lifetime_enforced: AtomicBool::new(lifetime_armed),
            stdout: Arc::new(Mutex::new(Capture::default())),
            stderr: Arc::new(Mutex::new(Capture::default())),
            stdout_done: AtomicBool::new(false),
            stderr_done: AtomicBool::new(false),
            changes,
        })
    }

    fn stream_pending(capture: &SharedCapture) -> Option<String> {
        let capture = lock(capture);
        if capture.complete && capture.error.is_none() {
            None
        } else {
            Some(
                capture
                    .error
                    .clone()
                    .unwrap_or_else(|| "reader has not reached EOF".to_string()),
            )
        }
    }

    fn stdout_pending(&self) -> Option<String> {
        Self::stream_pending(&self.stdout)
    }

    fn stderr_pending(&self) -> Option<String> {
        Self::stream_pending(&self.stderr)
    }

    fn tree_known_nonzero(&self) -> bool {
        let active = self.active();
        active != 0 && active != ACTIVE_UNKNOWN
    }

    fn has_pending_closing_evidence(&self) -> bool {
        self.stdout_pending().is_some()
            || self.stderr_pending().is_some()
            || self.tree_known_nonzero()
    }

    fn closing_converged(&self) -> bool {
        self.finished.load(Ordering::SeqCst)
            && self.stdout_pending().is_none()
            && self.stderr_pending().is_none()
            && !self.tree_known_nonzero()
    }

    /// Whether the journal side of this run still owes a fact.
    fn terminal_pending(&self) -> bool {
        self.terminal_owed.load(Ordering::SeqCst) && !self.terminal_settled.load(Ordering::SeqCst)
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
    /// The caller's explicit lifetime, if it named one. `None` means no wall-clock timer is
    /// armed; the process's lifetime is its owner's.
    lifetime_ms: Option<u64>,
    /// The deadline in force when the caller declared an explicit lifetime.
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
        if self.lifetime_ms.is_some() {
            "explicit"
        } else {
            "session_end"
        }
    }

    /// Whether this run's execution is over: the child is reaped, its tree was asked to empty
    /// and its readers were given their bounded moment. A durable terminal still being retried
    /// is a separate lightweight obligation, so it does not keep the whole process object in the
    /// resident window; pending reader/tree evidence is moved to a closing record instead.
    fn execution_finished(&self) -> bool {
        self.shared.life() != Life::Running && self.shared.finished.load(Ordering::SeqCst)
    }
}

/// The lightweight record left behind when a finished entry leaves the window while its reader,
/// output error or tree state is still unresolved. The turn-end settlement keeps reporting the
/// same pending evidence from here until EOF converges it.
#[derive(Clone)]
struct ClosingRecord {
    task_id: String,
    owner: pet_kernel::Identity,
    scope: OwnerScope,
    shared: Arc<Shared>,
}

/// Drops finished runs from the table once the recent-completion window is full.
///
/// The window is what a page reads a just-finished process from: its ordered chunks live here and
/// nowhere else, so the entry is kept for a while after it settles. Past the window the run is
/// history — its details, status and log references are in the branch facts, and its bytes are
/// read by offset from those references — so keeping the entry would only make this table a
/// second, less complete copy of the log.
///
/// The window reserves a place for every run that has not finished yet: the table is bounded by
/// the live work, never by the number of finished runs, so a run that settles after this pass
/// cannot push it over. Called on admission and on every read, it converges from both sides.
fn prune_closing(inner: &mut Inner) {
    inner
        .closing
        .retain(|_, record| !record.shared.closing_converged());
}

fn prune_finished(inner: &mut Inner) {
    prune_closing(inner);
    let mut finished: Vec<(u128, String)> = inner
        .entries
        .values()
        .filter(|entry| entry.execution_finished())
        .map(|entry| (entry.started_ms, entry.task_id.clone()))
        .collect();
    let in_flight = inner.entries.len() - finished.len();
    let keep = RECENT_COMPLETIONS_RETAINED.saturating_sub(in_flight);
    if finished.len() <= keep {
        return;
    }
    // Oldest first: the run a reader is least likely to be looking at is the one that started
    // first. The order is by start time rather than by settlement so two runs that finish out of
    // order cannot keep the table from reaching the bound.
    finished.sort();
    let excess = finished.len() - keep;
    for (_, task_id) in finished.into_iter().take(excess) {
        if let Some(entry) = inner.entries.remove(&task_id) {
            inner.retired += 1;
            if entry.shared.has_pending_closing_evidence() {
                let scope = lock(&entry.control).scope;
                inner.closing.insert(
                    task_id.clone(),
                    ClosingRecord {
                        task_id,
                        owner: entry.owner.clone(),
                        scope,
                        shared: Arc::clone(&entry.shared),
                    },
                );
            }
        }
    }
}

#[derive(Default)]
struct Inner {
    next: u64,
    entries: BTreeMap<String, Arc<Entry>>,
    /// Finished runs dropped from `entries` whose reader/output/tree state is still unresolved.
    closing: BTreeMap<String, ClosingRecord>,
    /// Finished runs dropped from `entries` because the window was full. Diagnostics for the
    /// bound: this number grows with history, `entries` does not.
    retired: u64,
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
    lifetime_ms: Option<u64>,
    keep_alive_requested: bool,
}

/// The durable start of one run, as the supervisor thread needs it to settle what it owes.
///
/// It is written into a latch shared with the caller as soon as the started fact exists, so an
/// abort, a gate timeout or a publish refusal all find the same obligation instead of leaving
/// a durable start with no terminal.
#[derive(Clone)]
struct SupervisionStart {
    task_id: String,
    revision: u64,
    journal: Option<Arc<dyn BackgroundJournal>>,
}

#[derive(Default)]
struct HandoffState {
    start: Option<SupervisionStart>,
    supervisor_gone: bool,
    process_withdrawn: bool,
    terminal_taken: bool,
}

type StartLatch = Arc<Mutex<HandoffState>>;

/// Publishes the durable start into the handoff. Returns the obligation when the supervisor has
/// already left, so the caller present after the timeout takes over the terminal.
fn handoff_publish(latch: &StartLatch, start: SupervisionStart) -> Option<SupervisionStart> {
    let mut handoff = lock(latch);
    handoff.start = Some(start.clone());
    if handoff.supervisor_gone && !handoff.terminal_taken {
        handoff.terminal_taken = true;
        Some(start)
    } else {
        None
    }
}

/// The supervisor accepts Run: it takes whatever start the caller published.
fn handoff_supervisor_run(latch: &StartLatch) -> Option<SupervisionStart> {
    let mut handoff = lock(latch);
    let start = handoff.start.clone();
    if start.as_ref().is_some_and(|start| start.journal.is_some()) {
        handoff.terminal_taken = true;
    }
    start
}

/// The supervisor leaves the gate path (abort, timeout or disappeared caller). It marks itself
/// gone and takes the durable start if one was published before that mark; a caller publishing
/// afterwards sees `supervisor_gone` and takes the obligation instead.
fn handoff_supervisor_withdraw(
    latch: &StartLatch,
    withdrawn: bool,
    shared: &Shared,
) -> Option<SupervisionStart> {
    let mut handoff = lock(latch);
    handoff.supervisor_gone = true;
    handoff.process_withdrawn |= withdrawn;
    if handoff.terminal_taken {
        return None;
    }
    let start = handoff.start.clone()?;
    handoff.terminal_taken = true;
    if start.journal.is_some() {
        shared.terminal_owed.store(true, Ordering::SeqCst);
        shared.terminal_settled.store(false, Ordering::SeqCst);
    }
    Some(start)
}

/// The caller takes the terminal obligation when the supervisor already left without taking it.
fn handoff_caller_take_if_gone(latch: &StartLatch) -> Option<SupervisionStart> {
    let mut handoff = lock(latch);
    if !handoff.supervisor_gone || handoff.terminal_taken {
        return None;
    }
    let start = handoff.start.clone()?;
    handoff.terminal_taken = true;
    Some(start)
}

fn handoff_snapshot(latch: &StartLatch) -> (bool, bool) {
    let handoff = lock(latch);
    (handoff.supervisor_gone, handoff.process_withdrawn)
}

/// What the caller tells the supervisor thread once the process is running.
enum StartGate {
    /// Register and supervise it. `confirm` answers only after the supervisor accepted the handoff.
    Run {
        confirm: std::sync::mpsc::SyncSender<bool>,
    },
    /// Withdraw it. The answer says whether the process is confirmed gone, so the caller can
    /// report "killed" instead of guessing.
    Abort {
        confirm: std::sync::mpsc::SyncSender<bool>,
    },
}

/// How much of this start happened, as the refusal must distinguish it.
///
/// These are four different facts, and collapsing them is how a start that really ran gets
/// reported as "nothing happened":
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum StartState {
    /// No process was created.
    NotStarted,
    /// A process was created and is confirmed gone.
    StoppedAfterStart,
    /// A durable start exists; its terminal is still being persisted.
    TerminalPending,
    /// A process may exist and its end is not confirmed.
    Unconfirmed,
}

impl StartState {
    fn label(self) -> &'static str {
        match self {
            StartState::NotStarted => "not_started",
            StartState::StoppedAfterStart => "stopped_after_start",
            StartState::TerminalPending => "terminal_pending",
            StartState::Unconfirmed => "unconfirmed",
        }
    }

    /// `(side_effect_started, execution_quiescent)` for the answer.
    ///
    /// Only a start that never created a process may claim "no side effect", and only a start
    /// whose process is confirmed gone may claim quiescence.
    fn flags(self) -> (bool, bool) {
        match self {
            StartState::NotStarted => (false, true),
            StartState::StoppedAfterStart => (true, true),
            StartState::TerminalPending => (true, true),
            StartState::Unconfirmed => (true, false),
        }
    }
}

/// Why a start did not become a registered process.
struct StartFailure {
    class: ErrorClass,
    summary: String,
    state: StartState,
}

impl StartFailure {
    fn external(summary: String) -> StartFailure {
        StartFailure {
            class: ErrorClass::ExternalError,
            summary,
            state: StartState::NotStarted,
        }
    }
}

/// How long `exec.start` waits for the supervisor thread to report a pid.
///
/// A spawn is microseconds; this bound exists so a machine that cannot create a process at all
/// fails the call instead of hanging it.
const SPAWN_CONFIRM: Duration = Duration::from_secs(30);

/// Test seam between publishing the durable start into the handoff and telling the supervisor
/// to supervise the process. A test can pause here while the supervisor's start gate times out,
/// which is the order where both sides race for the terminal obligation.
pub const START_BEFORE_GATE_RUN_SEAM: &str = "tools.background.start_before_gate_run";

/// Test seam inside `StoreBackgroundJournal::started`, immediately after the publish failure
/// confirmed the row is durable and before the follow-up read that decides whether the start is
/// queued behind an earlier unpublished row.
pub const START_DURABLE_READ_SEAM: &str = "tools.background.journal.started_before_durable_read";

/// Lifecycle waits, configurable by tests that need to drive a gate timeout rather than wait
/// the production default.
#[derive(Clone, Copy, Debug)]
struct Timings {
    spawn_confirm: Duration,
    start_gate: Duration,
    stop_confirm: Duration,
}

impl Default for Timings {
    fn default() -> Timings {
        Timings {
            spawn_confirm: SPAWN_CONFIRM,
            start_gate: SPAWN_CONFIRM,
            stop_confirm: STOP_CONFIRM,
        }
    }
}

/// Every background process this deployment owns.
///
/// One instance per tool registry. The harness hands the same instance back on a rebuild, so a
/// settings change does not silently abandon — and thereby kill — what is already running.
pub struct BackgroundProcesses {
    inner: Mutex<Inner>,
    blobs: Mutex<Option<Arc<dyn crate::output_blob::OutputBlob>>>,
    retention: Mutex<Option<Arc<dyn RetentionLog>>>,
    /// The one lock every decision about a registered process is taken under: a retain, a stop
    /// and the turn-end settlement are serialized against each other, so two of them cannot
    /// each believe they decided the same process.
    control: Mutex<()>,
    /// Terminal notifications, one callback list per deployment.
    changes: Arc<BackgroundChange>,
    /// The durable fact journal, when the host has a store. It is the source of truth for
    /// started/ended facts and receipt acceptance; the in-memory table only owns live processes.
    journal: Mutex<Option<Arc<dyn BackgroundJournal>>>,
    /// Production waits, overridable by a test seam.
    timings: Mutex<Timings>,
    retry: Arc<RetryScheduler>,
}

impl Default for BackgroundProcesses {
    fn default() -> BackgroundProcesses {
        let changes = Arc::new(BackgroundChange::default());
        let retry = Arc::new(RetryScheduler::new(Arc::clone(&changes)));
        BackgroundProcesses {
            inner: Mutex::new(Inner::default()),
            blobs: Mutex::new(None),
            retention: Mutex::new(None),
            control: Mutex::new(()),
            changes,
            journal: Mutex::new(None),
            timings: Mutex::new(Timings::default()),
            retry,
        }
    }
}

/// One `exec.start` fact to persist.
#[derive(Clone, Debug)]
pub struct ExecStartRecord {
    pub identity: pet_kernel::Identity,
    pub task_id: String,
    pub program: String,
    pub args: Vec<String>,
    pub cwd: String,
}

/// One terminal fact to persist. `revision` matches the started fact for the same process run;
/// the receipt is `exec:<taskId>@<revision>`.
#[derive(Clone, Debug)]
pub struct ExecEndedRecord {
    pub identity: pet_kernel::Identity,
    pub task_id: String,
    pub revision: u64,
    pub program: String,
    pub status: &'static str,
    pub exit_code: Option<i64>,
    pub stop_reason: Option<String>,
    pub stdout_ref: Option<pet_kernel::BlobRef>,
    pub stderr_ref: Option<pet_kernel::BlobRef>,
}

/// One receipt acceptance to persist (written only after an answered request).
#[derive(Clone, Debug)]
pub struct ExecAcceptedRecord {
    pub identity: pet_kernel::Identity,
    pub task_id: String,
    pub revision: u64,
}

/// One finished stream's log reference, recorded after its run's terminal fact.
///
/// The terminal fact is immutable, and a stream can finish its drain after that fact was
/// written. This record is how the reference still reaches the log without turning the terminal
/// into a different fact: it names the same run (`taskId@revision`) and exactly one stream.
#[derive(Clone, Debug)]
pub struct ExecOutputRecord {
    pub identity: pet_kernel::Identity,
    pub task_id: String,
    pub revision: u64,
    /// `stdout` or `stderr`.
    pub stream: &'static str,
    pub blob: pet_kernel::BlobRef,
    /// Whether the reader reached EOF, or stopped with an error instead.
    pub complete: bool,
    pub error: Option<String>,
}

/// A durable-fact write that did not complete.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum JournalError {
    /// The store could not take the fact right now. The same deterministic record may be
    /// retried: the retry either writes it once or publishes the one durable row.
    ///
    /// `durable` names the revision whose row is already in the log — the append committed and
    /// the publish was refused — when the writer knows it. A start that gets one still owes a
    /// terminal for a run that exists, and must not be reported as "nothing happened".
    Unavailable {
        message: String,
        durable: Option<u64>,
    },
    /// The deterministic id already names a different fact. A retry cannot fix that, and
    /// answering `Ok` would silently replace a real terminal with an invented one.
    Conflict(String),
}

impl JournalError {
    pub fn message(&self) -> &str {
        match self {
            JournalError::Unavailable { message, .. } | JournalError::Conflict(message) => message,
        }
    }

    /// The revision whose row is durable but invisible, when the writer could tell.
    pub fn durable(&self) -> Option<u64> {
        match self {
            JournalError::Unavailable { durable, .. } => *durable,
            JournalError::Conflict(_) => None,
        }
    }

    pub fn is_conflict(&self) -> bool {
        matches!(self, JournalError::Conflict(_))
    }
}

impl std::fmt::Display for JournalError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.message())
    }
}

/// The revision a started fact was written at, and whether it is visible yet.
///
/// `published: false` is the append-committed/publish-refused case: the run exists in the log
/// and a terminal is owed for it, so the caller must not treat the start as absent.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StartFact {
    pub revision: u64,
    pub published: bool,
}

/// One finished fact from a branch's canonical exec history, as `exec.list` reports it.
///
/// This is the read-side twin of [`ExecEndedRecord`]: the journal projects its own event lane
/// into this shape, and the tool does not re-derive history from live entries. A fact is either
/// a real terminal (`"completed"`, `"failed"`, `"cancelled"`, `"stopped"`) or an inherited
/// ancestor start with no inherited terminal (`"unknown"`, `orphaned`).
#[derive(Clone, Debug)]
pub struct BranchExecProjectedFact {
    pub task_id: String,
    pub revision: u64,
    pub status: String,
    pub exit_code: Option<i64>,
    pub stop_reason: Option<String>,
    pub program: String,
    pub stdout_ref: Option<pet_kernel::BlobRef>,
    pub stderr_ref: Option<pet_kernel::BlobRef>,
    /// Effective consumption reported outward: either the replayable `async_consumed` fact
    /// written with a served reply or the legacy `background_accepted` event.
    pub accepted: bool,
    pub orphaned: bool,
}

/// The exec state one branch's canonical history carries.
#[derive(Clone, Debug, Default)]
pub struct BranchExecProjection {
    /// Open started facts owned by this branch, keyed by task id with the open revision.
    pub running: BTreeMap<String, u64>,
    /// Terminal and orphaned facts in canonical order.
    pub facts: Vec<BranchExecProjectedFact>,
}

/// Durable event journal for background process facts. `pet-tools` cannot own a store, so the
/// host implements this over the same branch event log it already uses for retention and logs.
pub trait BackgroundJournal: Send + Sync {
    /// The next `bg-<n>` id the durable history has not used, when the journal owns the
    /// deployment's process numbering. `None` leaves id allocation to the in-memory registry.
    fn next_task_id(&self) -> Result<Option<String>, String> {
        Ok(None)
    }
    /// Persists the started fact and reports the revision its run was written at, and whether
    /// that row is already visible.
    fn started(&self, record: &ExecStartRecord) -> Result<StartFact, JournalError>;
    /// Persists the terminal fact idempotently; returns the durable event id.
    fn ended(&self, record: &ExecEndedRecord) -> Result<String, JournalError>;
    /// Persists one finished stream's log reference idempotently; returns the durable event id.
    fn output_finalized(&self, record: &ExecOutputRecord) -> Result<String, JournalError>;
    /// Persists one receipt acceptance idempotently; returns the durable event id.
    fn accepted(&self, record: &ExecAcceptedRecord) -> Result<String, JournalError>;

    /// The exec state the caller's own branch lineage carries, or `None` when this journal
    /// has no branch projection to offer (an in-memory deployment in a unit test).
    ///
    /// `exec.list` reads history through this one method so the fork cut, the inherited-orphan
    /// projection and the live registry cannot drift into two different answers about the same
    /// process. The default keeps journals that predate the read side working: they answer
    /// `None` and the tool falls back to the live registry scoped to the caller's branch.
    fn branch_state(
        &self,
        identity: &pet_kernel::Identity,
    ) -> Result<Option<BranchExecProjection>, String> {
        let _ = identity;
        Ok(None)
    }
}

/// The numeric suffix of a `bg-<n>` id, or `None` when the text is not one.
pub fn task_id_number(task_id: &str) -> Option<u64> {
    let digits = task_id.strip_prefix("bg-")?;
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok()
}

/// The receipt shape shared by the durable log and the model-facing projection.
pub fn exec_receipt(task_id: &str, revision: u64) -> String {
    format!("exec:{task_id}@{revision}")
}

#[derive(Default)]
struct BackgroundChange {
    observers: Mutex<Vec<Arc<dyn Fn() + Send + Sync>>>,
}

impl BackgroundChange {
    fn observe(&self, observer: Arc<dyn Fn() + Send + Sync>) {
        lock(&self.observers).push(observer);
    }

    fn notify(&self) {
        let observers = lock(&self.observers).clone();
        for observer in observers {
            observer();
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RetryKind {
    Terminal,
    Output(&'static str),
}

impl RetryKind {
    fn label(self) -> &'static str {
        match self {
            RetryKind::Terminal => "terminal",
            RetryKind::Output(stream) => stream,
        }
    }

    fn kind_name(self) -> &'static str {
        match self {
            RetryKind::Terminal => "terminal",
            RetryKind::Output(_) => "output",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TerminalOutcome {
    Settled,
    Conflict,
    Pending,
}

#[derive(Clone)]
enum FactRecord {
    Terminal(ExecEndedRecord),
    Output(ExecOutputRecord),
}

impl FactRecord {
    fn write(&self, journal: &dyn BackgroundJournal) -> Result<String, JournalError> {
        match self {
            FactRecord::Terminal(record) => journal.ended(record),
            FactRecord::Output(record) => journal.output_finalized(record),
        }
    }
}

struct RetryEntry {
    id: u64,
    session_id: String,
    branch_id: String,
    task_id: String,
    revision: u64,
    kind: RetryKind,
    journal: Arc<dyn BackgroundJournal>,
    record: Option<FactRecord>,
    weak_shared: Weak<Shared>,
    attempts: u32,
    next_at: Instant,
    last_error: Option<String>,
    in_flight: bool,
}

struct ConflictEvidence {
    session_id: String,
    branch_id: String,
    task_id: String,
    revision: u64,
    kind: &'static str,
    error: String,
}

struct RetryState {
    entries: Vec<RetryEntry>,
    conflicts: std::collections::VecDeque<ConflictEvidence>,
    next_id: u64,
    worker_running: bool,
    shutdown: bool,
}

struct RetryTiming {
    base: Duration,
    max: Duration,
}

/// One lightweight retry scheduler per registry.
///
/// Terminal and stream-reference facts are obligations, not process objects: a store that keeps
/// refusing them must not pin a process entry, a supervisor thread and a reader thread per run.
/// The scheduler owns one worker for all retries, keeps the debt visible while it is owed, and
/// resolves a deterministic-id conflict into an explicit recorded outcome instead of retrying
/// forever.
pub struct RetryScheduler {
    state: Mutex<RetryState>,
    signal: std::sync::Condvar,
    timing: Mutex<RetryTiming>,
    changes: Arc<BackgroundChange>,
}

impl RetryScheduler {
    fn new(changes: Arc<BackgroundChange>) -> RetryScheduler {
        RetryScheduler {
            state: Mutex::new(RetryState {
                entries: Vec::new(),
                conflicts: std::collections::VecDeque::new(),
                next_id: 1,
                worker_running: false,
                shutdown: false,
            }),
            signal: std::sync::Condvar::new(),
            timing: Mutex::new(RetryTiming {
                base: Duration::from_millis(50),
                max: Duration::from_secs(1),
            }),
            changes,
        }
    }

    fn set_timing(&self, base: Duration, max: Duration) {
        *lock(&self.timing) = RetryTiming { base, max };
    }

    fn timing(&self) -> (Duration, Duration) {
        let timing = lock(&self.timing);
        (timing.base, timing.max)
    }

    fn register_terminal(
        &self,
        identity: &pet_kernel::Identity,
        task_id: &str,
        revision: u64,
        journal: Arc<dyn BackgroundJournal>,
        shared: &Arc<Shared>,
    ) -> u64 {
        let mut state = lock(&self.state);
        let id = state.next_id;
        state.next_id = state.next_id.saturating_add(1);
        state.entries.push(RetryEntry {
            id,
            session_id: identity.session_id.clone(),
            branch_id: identity.branch_id.clone(),
            task_id: task_id.to_string(),
            revision,
            kind: RetryKind::Terminal,
            journal,
            record: None,
            weak_shared: Arc::downgrade(shared),
            attempts: 0,
            next_at: Instant::now(),
            last_error: None,
            in_flight: false,
        });
        id
    }

    fn settle_terminal(
        self: &Arc<Self>,
        id: u64,
        journal: Arc<dyn BackgroundJournal>,
        record: ExecEndedRecord,
        shared: &Arc<Shared>,
    ) -> TerminalOutcome {
        let result = journal.ended(&record);
        let mut state = lock(&self.state);
        match result {
            Ok(_) => {
                state.entries.retain(|entry| entry.id != id);
                self.signal.notify_all();
                drop(state);
                shared.terminal_settled.store(true, Ordering::SeqCst);
                self.changes.notify();
                TerminalOutcome::Settled
            }
            Err(error) if error.is_conflict() => {
                state.entries.retain(|entry| entry.id != id);
                push_conflict(
                    &mut state,
                    ConflictEvidence {
                        session_id: record.identity.session_id.clone(),
                        branch_id: record.identity.branch_id.clone(),
                        task_id: record.task_id.clone(),
                        revision: record.revision,
                        kind: "terminal",
                        error: error.message().to_string(),
                    },
                );
                self.signal.notify_all();
                drop(state);
                eprintln!(
                    "pet-tools: background terminal fact for {} names a different fact already \
                     in the log ({error}); recorded as an explicit conflict terminal",
                    record.task_id
                );
                shared.terminal_settled.store(true, Ordering::SeqCst);
                self.changes.notify();
                TerminalOutcome::Conflict
            }
            Err(error) => {
                let (base, _max) = self.timing();
                if let Some(entry) = state.entries.iter_mut().find(|entry| entry.id == id) {
                    entry.record = Some(FactRecord::Terminal(record.clone()));
                    entry.attempts = entry.attempts.saturating_add(1);
                    entry.last_error = Some(error.message().to_string());
                    entry.next_at = Instant::now() + base;
                    entry.in_flight = false;
                }
                ensure_worker(self, &mut state);
                self.signal.notify_all();
                drop(state);
                eprintln!(
                    "pet-tools: background terminal fact for {} was not recorded: {error}; \
                     the shared retry scheduler will retry it",
                    record.task_id
                );
                shared.terminal_settled.store(false, Ordering::SeqCst);
                TerminalOutcome::Pending
            }
        }
    }

    fn settle_output(
        self: &Arc<Self>,
        journal: Arc<dyn BackgroundJournal>,
        record: ExecOutputRecord,
        shared: &Weak<Shared>,
    ) {
        let result = journal.output_finalized(&record);
        match result {
            Ok(_) => {}
            Err(error) if error.is_conflict() => {
                let mut state = lock(&self.state);
                push_conflict(
                    &mut state,
                    ConflictEvidence {
                        session_id: record.identity.session_id.clone(),
                        branch_id: record.identity.branch_id.clone(),
                        task_id: record.task_id.clone(),
                        revision: record.revision,
                        kind: RetryKind::Output(record.stream).label(),
                        error: error.message().to_string(),
                    },
                );
                eprintln!(
                    "pet-tools: background {} log reference for {} names a different fact \
                     already in the log ({error}); recorded as an explicit conflict terminal",
                    record.stream, record.task_id
                );
            }
            Err(error) => {
                let (base, _max) = self.timing();
                let mut state = lock(&self.state);
                let id = state.next_id;
                state.next_id = state.next_id.saturating_add(1);
                state.entries.push(RetryEntry {
                    id,
                    session_id: record.identity.session_id.clone(),
                    branch_id: record.identity.branch_id.clone(),
                    task_id: record.task_id.clone(),
                    revision: record.revision,
                    kind: RetryKind::Output(record.stream),
                    journal,
                    record: Some(FactRecord::Output(record.clone())),
                    weak_shared: shared.clone(),
                    attempts: 1,
                    next_at: Instant::now() + base,
                    last_error: Some(error.message().to_string()),
                    in_flight: false,
                });
                ensure_worker(self, &mut state);
                self.signal.notify_all();
                drop(state);
                eprintln!(
                    "pet-tools: background {} log reference for {} was not recorded: {error}; \
                     the shared retry scheduler will retry it",
                    record.stream, record.task_id
                );
            }
        }
    }

    fn pending_terminal(&self, session_id: &str, branch_id: &str, task_id: &str) -> bool {
        let state = lock(&self.state);
        state.entries.iter().any(|entry| {
            matches!(entry.kind, RetryKind::Terminal)
                && entry.session_id == session_id
                && entry.branch_id == branch_id
                && entry.task_id == task_id
        })
    }

    fn debt_to_value(&self) -> Value {
        let state = lock(&self.state);
        let pending: Vec<Value> = state
            .entries
            .iter()
            .map(|entry| {
                json!({
                    "taskId": entry.task_id,
                    "sessionId": entry.session_id,
                    "branchId": entry.branch_id,
                    "revision": entry.revision,
                    "kind": entry.kind.kind_name(),
                    "stream": match entry.kind {
                        RetryKind::Terminal => Value::Null,
                        RetryKind::Output(stream) => json!(stream),
                    },
                    "phase": if entry.record.is_none() { "preparing" } else { "retrying" },
                    "attempts": entry.attempts,
                    "lastError": entry.last_error,
                    "nextAttemptInMs": entry
                        .next_at
                        .saturating_duration_since(Instant::now())
                        .as_millis() as u64,
                })
            })
            .collect();
        let conflicts: Vec<Value> = state
            .conflicts
            .iter()
            .map(|record| {
                json!({
                    "taskId": record.task_id,
                    "sessionId": record.session_id,
                    "branchId": record.branch_id,
                    "revision": record.revision,
                    "kind": record.kind,
                    "error": record.error,
                    "state": "conflict_terminal",
                })
            })
            .collect();
        json!({"pending": pending, "conflicts": conflicts})
    }

    fn shutdown(&self) {
        let mut state = lock(&self.state);
        state.shutdown = true;
        state.entries.clear();
        self.signal.notify_all();
    }

    fn worker(self: Arc<Self>) {
        loop {
            let work = {
                let mut state = lock(&self.state);
                loop {
                    if state.shutdown {
                        state.worker_running = false;
                        return;
                    }
                    if !state
                        .entries
                        .iter()
                        .any(|entry| entry.record.is_some() && !entry.in_flight)
                    {
                        state.worker_running = false;
                        return;
                    }
                    let now = Instant::now();
                    let mut blocked: BTreeSet<(String, String, String)> = BTreeSet::new();
                    let mut earliest: Option<Instant> = None;
                    let mut picked: Option<usize> = None;
                    for (index, entry) in state.entries.iter().enumerate() {
                        let key = (
                            entry.session_id.clone(),
                            entry.branch_id.clone(),
                            entry.task_id.clone(),
                        );
                        if blocked.contains(&key) {
                            continue;
                        }
                        if entry.in_flight || entry.record.is_none() {
                            blocked.insert(key);
                            continue;
                        }
                        if entry.next_at <= now {
                            picked = Some(index);
                            break;
                        }
                        blocked.insert(key);
                        earliest = Some(match earliest {
                            Some(current) => current.min(entry.next_at),
                            None => entry.next_at,
                        });
                    }
                    if let Some(index) = picked {
                        let entry = &mut state.entries[index];
                        entry.in_flight = true;
                        break Some((
                            entry.id,
                            Arc::clone(&entry.journal),
                            entry.record.clone().expect("checked"),
                            entry.weak_shared.clone(),
                            entry.kind,
                            entry.session_id.clone(),
                            entry.branch_id.clone(),
                            entry.task_id.clone(),
                            entry.revision,
                        ));
                    }
                    if let Some(wake) = earliest {
                        let wait = wake.saturating_duration_since(now);
                        let (guard, _) = self
                            .signal
                            .wait_timeout(state, wait)
                            .unwrap_or_else(|poison| poison.into_inner());
                        state = guard;
                    } else {
                        state = self
                            .signal
                            .wait(state)
                            .unwrap_or_else(|poison| poison.into_inner());
                    }
                }
            };
            let Some((
                id,
                journal,
                record,
                weak_shared,
                kind,
                session_id,
                branch_id,
                task_id,
                revision,
            )) = work
            else {
                continue;
            };
            let result = record.write(journal.as_ref());
            let mut notify = false;
            let mut state = lock(&self.state);
            if state.shutdown {
                state.worker_running = false;
                return;
            }
            match result {
                Ok(_) => {
                    state.entries.retain(|entry| entry.id != id);
                    if matches!(kind, RetryKind::Terminal) {
                        if let Some(shared) = weak_shared.upgrade() {
                            shared.terminal_settled.store(true, Ordering::SeqCst);
                        }
                        notify = true;
                    }
                }
                Err(error) if error.is_conflict() => {
                    state.entries.retain(|entry| entry.id != id);
                    push_conflict(
                        &mut state,
                        ConflictEvidence {
                            session_id: session_id.clone(),
                            branch_id: branch_id.clone(),
                            task_id: task_id.clone(),
                            revision,
                            kind: kind.label(),
                            error: error.message().to_string(),
                        },
                    );
                    if matches!(kind, RetryKind::Terminal) {
                        if let Some(shared) = weak_shared.upgrade() {
                            shared.terminal_settled.store(true, Ordering::SeqCst);
                        }
                        notify = true;
                    }
                    eprintln!(
                        "pet-tools: background {} for {task_id} names a different fact already \
                         in the log ({error}); recorded as an explicit conflict terminal",
                        kind.label()
                    );
                }
                Err(error) => {
                    let (base, max) = self.timing();
                    if let Some(entry) = state.entries.iter_mut().find(|entry| entry.id == id) {
                        entry.in_flight = false;
                        entry.attempts = entry.attempts.saturating_add(1);
                        entry.last_error = Some(error.message().to_string());
                        let shift = entry.attempts.min(10);
                        let delay = base.saturating_mul(1u32 << shift).min(max);
                        entry.next_at = Instant::now() + delay;
                    }
                }
            }
            self.signal.notify_all();
            drop(state);
            if notify {
                self.changes.notify();
            }
        }
    }
}

fn ensure_worker(scheduler: &Arc<RetryScheduler>, state: &mut RetryState) {
    if state.worker_running || state.shutdown {
        return;
    }
    if !state
        .entries
        .iter()
        .any(|entry| entry.record.is_some() && !entry.in_flight)
    {
        return;
    }
    state.worker_running = true;
    let scheduler = Arc::clone(scheduler);
    std::thread::spawn(move || scheduler.worker());
}

fn push_conflict(state: &mut RetryState, evidence: ConflictEvidence) {
    const MAX_CONFLICTS: usize = 64;
    if state.conflicts.len() >= MAX_CONFLICTS {
        state.conflicts.pop_front();
    }
    state.conflicts.push_back(evidence);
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

    /// Attaches the durable fact journal for started/ended events and receipt acceptance.
    pub fn set_journal(&self, journal: Arc<dyn BackgroundJournal>) {
        *lock(&self.journal) = Some(journal);
    }

    /// Overrides the lifecycle waits. Tests driving a start-gate timeout use this; a production
    /// caller has no reason to shorten the waits.
    #[doc(hidden)]
    pub fn set_lifecycle_timings(
        &self,
        spawn_confirm: Duration,
        start_gate: Duration,
        stop_confirm: Duration,
    ) {
        *lock(&self.timings) = Timings {
            spawn_confirm,
            start_gate,
            stop_confirm,
        };
    }

    fn timings(&self) -> Timings {
        *lock(&self.timings)
    }

    /// Visible account of durable facts this registry still owes or has resolved as conflicts.
    #[doc(hidden)]
    pub fn journal_debt(&self) -> Value {
        self.retry.debt_to_value()
    }

    /// Test seam for the shared retry scheduler backoff.
    #[doc(hidden)]
    pub fn set_retry_timing(&self, base: Duration, max: Duration) {
        self.retry.set_timing(base, max);
    }

    /// The exec state the caller's branch lineage carries, through the attached journal.
    ///
    /// `Ok(None)` is "this deployment has no durable projection", not "no history": the tool
    /// falls back to live entries scoped to the branch and says so in its own answer.
    pub fn branch_state(
        &self,
        identity: &pet_kernel::Identity,
    ) -> Result<Option<BranchExecProjection>, String> {
        let journal = lock(&self.journal).clone();
        match journal {
            Some(journal) => journal.branch_state(identity),
            None => Ok(None),
        }
    }

    /// Registers a callback fired when any process reaches a terminal state. The unified wait
    /// path uses it instead of polling process lists.
    pub fn observe_changes(&self, observer: Arc<dyn Fn() + Send + Sync>) {
        self.changes.observe(observer);
    }

    /// Spawns the program on its own thread, registers it, and returns the entry.
    ///
    /// The thread is not an optimisation: the process outlives the tool call, so *something*
    /// has to watch it, and that something also owns the job object. A process started on the
    /// caller's thread would be supervising itself into a call that is supposed to return at
    /// once — which is the shape `exec.run` already had.
    fn start(
        &self,
        spec: SpawnSpec,
        cancel: CancelToken,
    ) -> Result<(Arc<Entry>, StartFact), StartFailure> {
        let shared = Shared::new(spec.lifetime_ms.is_some(), Arc::clone(&self.changes));
        let (sender, receiver) = std::sync::mpsc::sync_channel::<Result<u32, StartFailure>>(1);
        let (gate_sender, gate_receiver) = std::sync::mpsc::channel::<StartGate>();
        // The handoff state every exit from this function reads: publish the durable start,
        // accept or abort the gate, or take over the terminal when the supervisor already left.
        let latch: StartLatch = Arc::new(Mutex::new(HandoffState::default()));
        let blobs = lock(&self.blobs).clone();
        let timings = self.timings();
        let supervisor = SupervisorContext {
            run: RunContext {
                spec: spec.clone(),
                resources: RunResources {
                    shared: Arc::clone(&shared),
                    scheduler: Arc::clone(&self.retry),
                    blobs,
                },
                cancel,
                latch: Arc::clone(&latch),
            },
            handshake: SpawnHandshake {
                sender,
                gate: gate_receiver,
                timings,
            },
        };
        std::thread::spawn(move || supervise_spawn(supervisor));
        let pid = match receiver.recv_timeout(timings.spawn_confirm) {
            Ok(Ok(pid)) => pid,
            Ok(Err(failure)) => return Err(failure),
            Err(_) => {
                // Nothing confirmed the pid. Whatever the thread started must not be left
                // running under an id nobody holds.
                shared.stop_because("the start could not be confirmed");
                return Err(withdrawn_failure(
                    &gate_sender,
                    &shared,
                    &latch,
                    &spec,
                    &self.retry,
                    timings,
                    format!(
                        "the start was not confirmed within {} ms, so it is being stopped and no task id was handed out",
                        timings.spawn_confirm.as_millis()
                    ),
                ));
            }
        };
        let journal = lock(&self.journal).clone();
        let persistent = match journal.as_ref() {
            Some(journal) => match journal.next_task_id() {
                Ok(Some(task_id)) => match task_id_number(&task_id) {
                    Some(number) => number,
                    None => {
                        return Err(withdrawn_failure(
                            &gate_sender,
                            &shared,
                            &latch,
                            &spec,
                            &self.retry,
                            timings,
                            format!(
                                "the background journal proposed an invalid task id \
                                 {task_id:?}; the process is being stopped and no task id was \
                                 handed out"
                            ),
                        ));
                    }
                },
                Ok(None) => 0,
                Err(error) => {
                    return Err(withdrawn_failure(
                        &gate_sender,
                        &shared,
                        &latch,
                        &spec,
                        &self.retry,
                        timings,
                        format!(
                            "the task id could not be allocated ({error}); the process is being \
                             stopped and no task id was handed out"
                        ),
                    ));
                }
            },
            None => 0,
        };
        let task_id = {
            let mut inner = lock(&self.inner);
            inner.next.checked_add(1).map(|local_next| {
                let next = local_next.max(persistent);
                inner.next = next;
                format!("bg-{next}")
            })
        };
        let Some(task_id) = task_id else {
            return Err(withdrawn_failure(
                &gate_sender,
                &shared,
                &latch,
                &spec,
                &self.retry,
                timings,
                "the background task id counter is exhausted; the process is being \
                 stopped and no task id was handed out"
                    .to_string(),
            ));
        };
        let fact = match journal.as_ref() {
            Some(journal) => match journal.started(&ExecStartRecord {
                identity: spec.owner.clone(),
                task_id: task_id.clone(),
                program: spec.program.clone(),
                args: spec.args.clone(),
                cwd: spec.cwd.clone(),
            }) {
                Ok(fact) => fact,
                Err(error) => {
                    // A start whose append committed and whose publish was refused is a run
                    // that exists: the handoff carries it, so whichever side is still present
                    // settles a terminal instead of leaving a durable start with no owner.
                    if let Some(revision) = error.durable() {
                        let start = SupervisionStart {
                            task_id: task_id.clone(),
                            revision,
                            journal: Some(Arc::clone(journal)),
                        };
                        if let Some(taken) = handoff_publish(&latch, start) {
                            if let Some(journal) = taken.journal.clone() {
                                let _ = settle_withdrawn_terminal(
                                    &self.retry,
                                    &shared,
                                    journal,
                                    &spec,
                                    &taken,
                                );
                            }
                        }
                    }
                    return Err(withdrawn_failure(
                        &gate_sender,
                        &shared,
                        &latch,
                        &spec,
                        &self.retry,
                        timings,
                        format!(
                            "the start fact could not be recorded ({error}); the process is being stopped and no task id was handed out"
                        ),
                    ));
                }
            },
            // Without a journal there is no branch fact to be visible or invisible: the
            // registry's own table is the whole record.
            None => StartFact {
                revision: 1,
                published: true,
            },
        };
        let start = SupervisionStart {
            task_id: task_id.clone(),
            revision: fact.revision,
            journal: journal.clone(),
        };
        if let Some(taken) = handoff_publish(&latch, start) {
            if let Some(journal) = taken.journal.clone() {
                let _ = settle_withdrawn_terminal(&self.retry, &shared, journal, &spec, &taken);
            }
            let state = failure_state_from_handoff(&shared, &latch);
            return Err(StartFailure {
                class: ErrorClass::InternalError,
                state,
                summary: "the supervisor had already withdrawn the process before the durable \
                          start could be registered; the still-present caller took over its \
                          terminal obligation"
                    .to_string(),
            });
        }
        let started_ms = pet_kernel::time::now_epoch_millis();
        let deadline_at = spec.lifetime_ms.map(|lifetime_ms| {
            pet_kernel::time::format_rfc3339_millis(
                started_ms.saturating_add(u128::from(lifetime_ms)),
            )
        });
        let entry = Arc::new(Entry {
            task_id: task_id.clone(),
            turn: spec.turn.clone(),
            owner: spec.owner.clone(),
            program: spec.program.clone(),
            resolved: spec.resolved.clone(),
            args: spec.args.clone(),
            cwd: spec.cwd.clone(),
            pid,
            started_at: pet_kernel::time::now_rfc3339_millis(),
            started_ms,
            lifetime_ms: spec.lifetime_ms,
            deadline_at,
            keep_alive_requested: spec.keep_alive_requested,
            control: Mutex::new(Control::new()),
            shared: Arc::clone(&shared),
        });
        {
            // Admission is where a long run of short execs passes through, so it is also where
            // the finished window is reaped: a deployment that starts work without ever reading
            // it must not keep every finished run either.
            let mut inner = lock(&self.inner);
            inner.entries.insert(task_id.clone(), Arc::clone(&entry));
            prune_finished(&mut inner);
        }
        pet_kernel::failpoint::hit(START_BEFORE_GATE_RUN_SEAM);
        let (run_confirm, run_accepted) = std::sync::mpsc::sync_channel::<bool>(1);
        let sent = gate_sender
            .send(StartGate::Run {
                confirm: run_confirm,
            })
            .is_ok();
        let accepted = sent && run_accepted.recv_timeout(timings.spawn_confirm).ok() == Some(true);
        if !accepted {
            lock(&self.inner).entries.remove(&task_id);
            shared.stop_because("the supervisor thread was gone");
            if let Some(taken) = handoff_caller_take_if_gone(&latch) {
                if let Some(journal) = taken.journal.clone() {
                    let _ = settle_withdrawn_terminal(&self.retry, &shared, journal, &spec, &taken);
                }
            }
            let state = failure_state_from_handoff(&shared, &latch);
            return Err(StartFailure {
                class: ErrorClass::InternalError,
                state,
                summary: "the supervisor thread was gone before the process could be supervised"
                    .to_string(),
            });
        }
        Ok((entry, fact))
    }

    /// The ones still running, for the ceiling.
    fn running(&self) -> Vec<Arc<Entry>> {
        self.snapshot()
            .into_iter()
            .filter(|entry| entry.shared.life() == Life::Running)
            .collect()
    }

    /// Whether this deployment still owns the run for the given scoped task id.
    ///
    /// "Owns" outlives "running": a process that exited while its terminal is still being
    /// persisted is a run this deployment is responsible for, and a recovery pass that settled
    /// it as an orphan would write a competing fact about a run its owner is still finishing.
    pub fn has_live_process(&self, session_id: &str, branch_id: &str, task_id: &str) -> bool {
        if self.retry.pending_terminal(session_id, branch_id, task_id) {
            return true;
        }
        self.snapshot().into_iter().any(|entry| {
            entry.task_id == task_id
                && entry.owner.session_id == session_id
                && entry.owner.branch_id == branch_id
                && (entry.shared.life() == Life::Running || entry.shared.terminal_pending())
        })
    }

    /// Stops what an *earlier* turn of this same session **and branch** left behind, and names
    /// what it stopped.
    ///
    /// Three things are deliberately out of reach here, because they belong to somebody else:
    /// a process the user retained (its owner is the session now, not a turn), a process
    /// another session started (this deployment holds it, this session does not own it), and a
    /// process another branch owns. The last one is the fork case: a child branch's first
    /// `exec.start` must not stop what the parent branch is still running, even though the two
    /// share a session and have different turn ids.
    fn reclaim_other_turns(&self, identity: &pet_kernel::Identity) -> Vec<String> {
        let mut stopped = Vec::new();
        let _gate = lock(&self.control);
        for entry in self.snapshot() {
            if entry.shared.life() != Life::Running {
                continue;
            }
            if entry.owner.session_id != identity.session_id
                || entry.owner.profile_id != identity.profile_id
                || entry.owner.branch_id != identity.branch_id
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

    /// The one stop decision both the page's control API and the model's `exec.stop` take.
    ///
    /// Record first, then signal, then wait for the supervisor's proof. Recording comes before
    /// the signal so a stop whose durable record was refused changes nothing, and both callers
    /// report the same refusal instead of one of them pretending the stop happened.
    fn stop_decide(
        &self,
        task_id: &str,
        actor: &pet_kernel::Identity,
        expected_revision: Option<u64>,
        reason: &str,
    ) -> Result<(Arc<Entry>, bool, bool), ControlRefusal> {
        let entry;
        let duplicate;
        let was_running;
        {
            let _gate = lock(&self.control);
            entry = self.owned(task_id, actor)?;
            let mut control = lock(&entry.control);
            check_revision(task_id, expected_revision, control.revision)?;
            // A stop decision that already exists is the answer: repeating it is not a second
            // act, whichever path took the first one (this port or the model's `exec.stop`).
            if control.stop_event.is_some() {
                return Ok((
                    Arc::clone(&entry),
                    true,
                    entry.shared.life() == Life::Running,
                ));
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
            duplicate = false;
        }
        let deadline = Instant::now() + self.timings().stop_confirm;
        while was_running && Instant::now() < deadline {
            if entry.shared.life() != Life::Running {
                break;
            }
            std::thread::sleep(POLL_INTERVAL);
        }
        Ok((entry, duplicate, was_running))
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
        let (entry, duplicate, _was_running) =
            self.stop_decide(task_id, actor, expected_revision, reason)?;
        let control = lock(&entry.control);
        Ok(answer(&entry, &control, duplicate))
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

    /// How many runs this deployment keeps in memory: the work that is live plus the
    /// recent-completion window. Diagnostics for the bound — it does not grow with history.
    pub fn resident(&self) -> usize {
        lock(&self.inner).entries.len()
    }

    /// How many finished runs left the table because the window was full.
    pub fn retired(&self) -> u64 {
        lock(&self.inner).retired
    }

    fn snapshot(&self) -> Vec<Arc<Entry>> {
        let mut inner = lock(&self.inner);
        prune_finished(&mut inner);
        inner.entries.values().cloned().collect()
    }

    fn closing_records(&self) -> Vec<ClosingRecord> {
        let mut inner = lock(&self.inner);
        prune_finished(&mut inner);
        inner.closing.values().cloned().collect()
    }

    fn prune_closing_now(&self) {
        let mut inner = lock(&self.inner);
        prune_closing(&mut inner);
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
        self.retry.shutdown();
    }
}

/// Tells the supervisor thread to withdraw the process it started, and waits for its proof.
///
/// A withdrawal is answered by the same thread that owns the job object, so "gone" is a fact
/// (the tree was terminated and the child reaped) rather than an inference from time passing.
/// A durable started fact outlives the withdrawal — the run exists and its terminal is still
/// being persisted — and the caller reports that as pending instead of solved.
fn failure_state_from_handoff(shared: &Shared, latch: &StartLatch) -> StartState {
    if shared.terminal_pending() {
        return StartState::TerminalPending;
    }
    let (gone, withdrawn) = handoff_snapshot(latch);
    if gone && withdrawn && shared.life() != Life::Running {
        StartState::StoppedAfterStart
    } else {
        StartState::Unconfirmed
    }
}

fn settle_withdrawn_terminal(
    scheduler: &Arc<RetryScheduler>,
    shared: &Arc<Shared>,
    journal: Arc<dyn BackgroundJournal>,
    spec: &SpawnSpec,
    start: &SupervisionStart,
) -> TerminalOutcome {
    shared.terminal_owed.store(true, Ordering::SeqCst);
    shared.terminal_settled.store(false, Ordering::SeqCst);
    let record = ExecEndedRecord {
        identity: spec.owner.clone(),
        task_id: start.task_id.clone(),
        revision: start.revision,
        program: spec.program.clone(),
        status: "cancelled",
        exit_code: None,
        stop_reason: Some("the start was withdrawn before the process was registered".to_string()),
        stdout_ref: None,
        stderr_ref: None,
    };
    let id = scheduler.register_terminal(
        &record.identity,
        &record.task_id,
        record.revision,
        Arc::clone(&journal),
        shared,
    );
    scheduler.settle_terminal(id, journal, record, shared)
}

fn withdraw_start(
    gate: &std::sync::mpsc::Sender<StartGate>,
    shared: &Arc<Shared>,
    latch: &StartLatch,
    spec: &SpawnSpec,
    scheduler: &Arc<RetryScheduler>,
    timings: Timings,
) -> StartState {
    let (confirm_sender, confirm_receiver) = std::sync::mpsc::sync_channel::<bool>(1);
    let mut confirmed = None;
    if gate
        .send(StartGate::Abort {
            confirm: confirm_sender,
        })
        .is_ok()
    {
        if let Ok(reaped) = confirm_receiver.recv_timeout(timings.spawn_confirm) {
            confirmed = Some(reaped);
        }
    }
    if let Some(reaped) = confirmed {
        if shared.terminal_pending() {
            return StartState::TerminalPending;
        }
        return if reaped {
            StartState::StoppedAfterStart
        } else {
            StartState::Unconfirmed
        };
    }
    // The gate is gone without answering. If the caller is the one still present after the
    // supervisor withdrew, it takes the known durable start and settles its terminal.
    if let Some(start) = handoff_caller_take_if_gone(latch) {
        if let Some(journal) = start.journal.clone() {
            let _ = settle_withdrawn_terminal(scheduler, shared, journal, spec, &start);
        }
    }
    failure_state_from_handoff(shared, latch)
}

fn withdrawn_failure(
    gate: &std::sync::mpsc::Sender<StartGate>,
    shared: &Arc<Shared>,
    latch: &StartLatch,
    spec: &SpawnSpec,
    scheduler: &Arc<RetryScheduler>,
    timings: Timings,
    summary: String,
) -> StartFailure {
    let state = withdraw_start(gate, shared, latch, spec, scheduler, timings);
    StartFailure {
        class: ErrorClass::InternalError,
        state,
        summary,
    }
}

/// Shared infrastructure for one supervised run: the process-visible state, the durable retry
/// scheduler, and the output blob port. Cloned into the supervisor and its detached readers.
#[derive(Clone)]
struct RunResources {
    shared: Arc<Shared>,
    scheduler: Arc<RetryScheduler>,
    blobs: Option<Arc<dyn crate::output_blob::OutputBlob>>,
}

/// One run's identity and owner signals. The latch is the start handshake shared with the caller;
/// `supervise_child` ignores it because it already accepted the run.
struct RunContext {
    spec: SpawnSpec,
    resources: RunResources,
    cancel: CancelToken,
    latch: StartLatch,
}

/// The spawn-time handshake with the caller: the pid reply, the gate instruction and its waits.
struct SpawnHandshake {
    sender: std::sync::mpsc::SyncSender<Result<u32, StartFailure>>,
    gate: std::sync::mpsc::Receiver<StartGate>,
    timings: Timings,
}

struct SupervisorContext {
    run: RunContext,
    handshake: SpawnHandshake,
}

/// One stream reader's inputs; the shared/retry/blob dependencies come from `RunResources`.
struct ReaderSpawn<R> {
    pipe: R,
    capture: SharedCapture,
    identity: pet_kernel::Identity,
    stream: &'static str,
    start: Option<SupervisionStart>,
    terminal_taken: Arc<AtomicBool>,
}

/// Runs the supervisor for one child, on its own thread.
///
/// The state machine, in order: the turn was cancelled → someone asked to stop → the process
/// itself exited → its lifetime ran out. Each has its own sentence, so the answer can say which
/// one happened instead of collapsing them into "gone".
fn supervise_spawn(context: SupervisorContext) {
    let SupervisorContext { run, handshake } = context;
    let SpawnHandshake {
        sender,
        gate,
        timings,
    } = handshake;
    // The tree is created before the spawn and the child is created suspended, so there is no
    // window in which it — or anything it starts — runs outside the container a kill reaches.
    let (mut tree, tree_unavailable) = ProcessTree::new();
    let mut command = crate::spawn_command(&run.spec.program, &run.spec.args, &run.spec.cwd);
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
        *lock(&run.resources.shared.reason) = None;
        // The fact travels in the entry's own answer; keeping it out of `stopReason` matters,
        // because "the tree cannot be enumerated" is not why the process stopped.
        let _ = reason;
    }
    // Nobody is waiting for this process any more: the call that asked for it is gone, and no
    // gate is coming.
    let caller_gone = sender.send(Ok(child.id())).is_err();
    if caller_gone {
        run.resources
            .shared
            .stop_because("the call that started it never returned");
    }
    let instruction = if caller_gone {
        None
    } else {
        gate.recv_timeout(timings.start_gate).ok()
    };
    match instruction {
        Some(StartGate::Run { confirm }) => match handoff_supervisor_run(&run.latch) {
            Some(start) => {
                let _ = confirm.send(true);
                supervise_child(child, tree, run, start);
            }
            // The caller promised a start and left none: nothing can be settled for this run,
            // and the process is not left running for a promise nobody kept.
            None => {
                let _ = confirm.send(false);
                withdraw(child, tree, &run, None);
            }
        },
        Some(StartGate::Abort { confirm }) => withdraw(child, tree, &run, Some(confirm)),
        None => withdraw(child, tree, &run, None),
    }
}

/// Kills and reaps one spawned-but-not-registered process, settles the terminal it owes, and
/// then answers whether the process is confirmed gone.
///
/// The terminal is attempted once before the answer, so a caller that reports "its terminal is
/// still being persisted" is not ahead of the fact; the remaining retries happen after the
/// answer, on this thread, so a refusing store cannot hold the tool call.
fn withdraw(
    mut child: Child,
    tree: ProcessTree,
    run: &RunContext,
    confirm: Option<std::sync::mpsc::SyncSender<bool>>,
) {
    if tree.job_assigned() {
        let _ = tree.terminate();
    }
    let _ = child.kill();
    let reaped = child.wait().is_ok();
    run.resources.shared.set_life(Life::Stopped);
    if let Some(start) = handoff_supervisor_withdraw(&run.latch, reaped, &run.resources.shared) {
        if let Some(journal) = start.journal.clone() {
            let _ = settle_withdrawn_terminal(
                &run.resources.scheduler,
                &run.resources.shared,
                journal,
                &run.spec,
                &start,
            );
        }
    }
    if let Some(confirm) = confirm {
        let _ = confirm.send(reaped);
    }
    run.resources.shared.finished.store(true, Ordering::SeqCst);
}

/// The supervisor body: one bounded loop, then one bounded drain.
///
/// The state machine, in order: the turn was cancelled → someone asked to stop → the process
/// itself exited → its lifetime ran out. Each has its own sentence, so the answer can say which
/// one happened instead of collapsing them into "gone".
fn supervise_child(mut child: Child, tree: ProcessTree, run: RunContext, start: SupervisionStart) {
    let RunContext {
        spec,
        resources,
        cancel,
        ..
    } = run;
    let shared = Arc::clone(&resources.shared);
    let scheduler = Arc::clone(&resources.scheduler);
    let lifetime_ms = spec.lifetime_ms;
    // The obligation comes with the started fact, not with the exit: from the moment this run
    // is supervised it owes a terminal, and a reader asking whether the run is still held must
    // see that for the whole life of the process — including the window between its exit and
    // the terminal's first write attempt.
    if start.journal.is_some() {
        shared.terminal_owed.store(true, Ordering::SeqCst);
        shared.terminal_settled.store(false, Ordering::SeqCst);
    }
    // Set once this supervisor has taken the terminal's output as it stands. A reader that
    // finishes later checks it and records its own log reference, so a slow drain cannot lose
    // the pointer to a stream that outlived the terminal's snapshot.
    let terminal_taken = Arc::new(AtomicBool::new(false));
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    if let Some(pipe) = stdout {
        // The reader is detached on purpose: a grandchild holding the write end must not be
        // able to wedge the supervisor, and the capture is bounded either way.
        spawn_reader(
            ReaderSpawn {
                pipe,
                capture: Arc::clone(&shared.stdout),
                identity: spec.owner.clone(),
                stream: "stdout",
                start: Some(start.clone()),
                terminal_taken: Arc::clone(&terminal_taken),
            },
            &resources,
        );
    }
    if let Some(pipe) = stderr {
        spawn_reader(
            ReaderSpawn {
                pipe,
                capture: Arc::clone(&shared.stderr),
                identity: spec.owner.clone(),
                stream: "stderr",
                start: Some(start.clone()),
                terminal_taken: Arc::clone(&terminal_taken),
            },
            &resources,
        );
    }
    let started_at = Instant::now();
    let lifetime = lifetime_ms.map(Duration::from_millis);
    let mut exit_code: Option<i64> = None;
    loop {
        // Both signals are re-read every pass, because the user can retire either one while
        // the process runs: retaining disarms the turn's token, and an explicit lifetime stays
        // in force after a retain. Without an explicit lifetime there is no wall-clock timer.
        if shared.turn_cancel_armed() && cancel.is_cancelled() {
            shared.stop_because("the turn was cancelled");
        } else if let (Some(lifetime_ms), Some(lifetime)) = (lifetime_ms, lifetime) {
            if shared.lifetime_enforced() && started_at.elapsed() >= lifetime {
                shared.stop_because(&format!("its {lifetime_ms} ms lifetime ran out"));
            }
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
    // Give the detached pipe readers a bounded moment to reach EOF so the terminal fact can
    // carry complete log references. The bound only protects the supervisor thread; a reader
    // held open elsewhere cannot wedge this notification forever.
    let reader_deadline = Instant::now() + Duration::from_millis(250);
    while (!lock(&shared.stdout).complete || !lock(&shared.stderr).complete)
        && Instant::now() < reader_deadline
    {
        std::thread::sleep(Duration::from_millis(2));
    }
    // Execution is over here: the child is reaped, its tree is empty and the readers are done
    // or bounded. That is the fact a turn's quiescence asks about, and it does not wait for the
    // journal, which can still be retrying against a store that refuses it.
    if let Some(journal) = start.journal.clone() {
        // Taken before the record is built: a reader that lands its reference after this point
        // knows the terminal no longer carries it.
        terminal_taken.store(true, Ordering::SeqCst);
        let exit_code = *lock(&shared.exit_code);
        let status = match shared.life() {
            Life::Stopped => "cancelled",
            Life::Unknown => "unknown",
            Life::Exited => {
                if exit_code == Some(0) {
                    "completed"
                } else {
                    "failed"
                }
            }
            Life::Running => "unknown",
        };
        let stop_reason = lock(&shared.reason).clone();
        let stdout_ref = lock(&shared.stdout).blob.clone();
        let stderr_ref = lock(&shared.stderr).blob.clone();
        let record = ExecEndedRecord {
            identity: spec.owner.clone(),
            task_id: start.task_id.clone(),
            revision: start.revision,
            program: spec.program.clone(),
            status,
            exit_code,
            stop_reason,
            stdout_ref,
            stderr_ref,
        };
        // The obligation is registered before the entry becomes prunable, so a snapshot that
        // retires it can never leave the durable start without an owner.
        let id = scheduler.register_terminal(
            &record.identity,
            &record.task_id,
            record.revision,
            Arc::clone(&journal),
            &shared,
        );
        shared.finished.store(true, Ordering::SeqCst);
        let _ = scheduler.settle_terminal(id, journal, record, &shared);
    } else {
        shared.finished.store(true, Ordering::SeqCst);
    }
    shared.changes.notify();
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

fn spawn_reader<R: Read + Send + 'static>(spawn: ReaderSpawn<R>, resources: &RunResources) {
    let ReaderSpawn {
        pipe,
        capture,
        identity,
        stream,
        start,
        terminal_taken,
    } = spawn;
    let blobs = resources.blobs.clone();
    let scheduler = Arc::clone(&resources.scheduler);
    let shared = Arc::clone(&resources.shared);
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
        let (blob, error) = {
            let mut capture = lock(&capture);
            capture.complete = reader.eof;
            match result {
                Ok(blob) => {
                    capture.blob = blob.clone();
                    (blob, None)
                }
                Err(error) => {
                    capture.error = Some(error.clone());
                    (None, Some(error))
                }
            }
        };
        if stream == "stdout" {
            shared.stdout_done.store(true, Ordering::SeqCst);
        } else {
            shared.stderr_done.store(true, Ordering::SeqCst);
        }
        // A stream that finished after the terminal fact was written still names its log: the
        // terminal is immutable, so the reference travels in a later fact of the same run and
        // the projection folds it back. A stream that finished before that point is already in
        // the terminal, and saying it twice would add a fact that changes nothing.
        let (Some(blob), Some(start)) = (blob, start) else {
            return;
        };
        if !terminal_taken.load(Ordering::SeqCst) {
            return;
        }
        let Some(journal) = start.journal.clone() else {
            return;
        };
        let record = ExecOutputRecord {
            identity: reader.identity.clone(),
            task_id: start.task_id.clone(),
            revision: start.revision,
            stream,
            blob,
            complete: reader.eof,
            error,
        };
        scheduler.settle_output(journal, record, &Arc::downgrade(&shared));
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

/// The refusal a start that created a process must carry.
///
/// A start that ran something is a different fact from one that never did, and a run that owes
/// a terminal is a third: the answer says which, so "nothing happened" is never claimed over a
/// process that really started.
fn refused_start(failure: &StartFailure) -> ToolExecution {
    let (side_effect_started, execution_quiescent) = failure.state.flags();
    let mut execution = started_execution(
        Outcome::Failed,
        Some(failure.class),
        failure.summary.clone(),
    );
    execution.side_effect_started = side_effect_started;
    execution.execution_quiescent = execution_quiescent;
    execution.details = Some(json!({"startState": failure.state.label()}));
    execution
}

#[cfg(test)]
thread_local! {
    static ENTRY_VIEW_BEFORE_REASON_HOOK: std::cell::RefCell<Option<Box<dyn FnOnce()>>> =
        const { std::cell::RefCell::new(None) };
}

#[cfg(test)]
fn set_entry_view_before_reason_hook(hook: impl FnOnce() + 'static) {
    ENTRY_VIEW_BEFORE_REASON_HOOK.with(|cell| {
        *cell.borrow_mut() = Some(Box::new(hook));
    });
}

#[cfg(test)]
fn run_entry_view_before_reason_hook() {
    ENTRY_VIEW_BEFORE_REASON_HOOK.with(|cell| {
        if let Some(hook) = cell.borrow_mut().take() {
            hook();
        }
    });
}

fn entry_view(entry: &Entry, viewer: Option<&pet_kernel::Identity>) -> Value {
    let turn = viewer.and_then(|identity| identity.turn_id.as_deref());
    let (scope, revision, retained_at, action_event) = {
        let control = lock(&entry.control);
        (
            control.scope,
            control.revision,
            control.retained_at.clone(),
            control.action_event.clone(),
        )
    };
    let state = entry.shared.life().label();
    let stdout = {
        let capture = lock(&entry.shared.stdout);
        capture.to_value("stdout")
    };
    #[cfg(test)]
    run_entry_view_before_reason_hook();
    let stop_reason = lock(&entry.shared.reason).clone();
    let exit_code = *lock(&entry.shared.exit_code);
    let stderr = {
        let capture = lock(&entry.shared.stderr);
        capture.to_value("stderr")
    };
    let active = entry.shared.active();
    json!({
        "taskId": entry.task_id,
        "state": state,
        "stopReason": stop_reason,
        "ownedByThisTurn": scope == OwnerScope::Turn && entry.turn.as_deref() == turn,
        "turnId": entry.turn,
        // Who holds it, and the revision of that holding: a page that offers "stop" names the
        // revision it read, so a decision taken from a stale view is refused instead of applied.
        "ownerScope": scope.label(),
        "ownerSessionId": entry.owner.session_id,
        "revision": revision,
        "retainedAt": retained_at,
        "userActionEventRef": action_event,
        "deadlineAt": entry.deadline_at,
        "deadlineScope": entry.deadline_scope(),
        // Whether each signal still reaches this process. Both are facts a page needs: after a
        // retain the turn's cancel is no longer armed, `lifetimeEnforced` is true only when the
        // caller declared an explicit `lifetimeMs`, and saying so is how "kept running" stops
        // meaning "killed by a timer nobody can see".
        "lifetimeEnforced": entry.shared.lifetime_enforced(),
        "cancelArmed": entry.shared.turn_cancel_armed(),
        "keepAlive": {
            "requested": entry.keep_alive_requested,
            "granted": scope == OwnerScope::Session,
            "grantSource": if scope == OwnerScope::Session { "user" } else { "none" },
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
        "exitCode": exit_code,
        // `null` is not zero: a tree the platform cannot enumerate is unknown, not empty.
        "activeProcesses": if active == ACTIVE_UNKNOWN { Value::Null } else { json!(active) },
        "stdout": stdout,
        "stderr": stderr,
    })
}

/// The branch section of `exec.list`: lineage facts first, then live turn-owned work.
///
/// `state.running` is the projection's answer about open runs; a run with a live handle here is
/// reported from the registry (pid, logs, tree), and one without a handle is reported as an
/// open fact with `live: false` instead of being invented as a process. A run the user
/// retained is skipped here because it belongs to the session section.
fn branch_views(
    entries: &[Arc<Entry>],
    identity: &pet_kernel::Identity,
    state: &BranchExecProjection,
    session_services: &[Arc<Entry>],
) -> (Vec<Value>, usize) {
    let mut views = Vec::new();
    let mut seen: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    for fact in &state.facts {
        views.push(history_view(fact));
        seen.insert(fact.task_id.clone());
    }
    let mut running = 0usize;
    for (task_id, revision) in &state.running {
        if session_services
            .iter()
            .any(|entry| &entry.task_id == task_id)
        {
            continue;
        }
        match live_entry(entries, identity, task_id) {
            Some(entry) => {
                if entry.shared.life() == Life::Running {
                    running += 1;
                }
                views.push(live_view(entry, identity));
            }
            None => views.push(projected_running_view(task_id, *revision)),
        }
        seen.insert(task_id.clone());
    }
    // A start whose durable row is still behind an earlier unpublished row is not in the
    // lineage yet. It is current-branch work, not a post-cut fact, so the list names it and
    // says the projection has not caught up.
    for entry in entries {
        if entry.owner.session_id != identity.session_id
            || entry.owner.profile_id != identity.profile_id
            || entry.owner.branch_id != identity.branch_id
            || seen.contains(&entry.task_id)
            || lock(&entry.control).scope != OwnerScope::Turn
        {
            continue;
        }
        let mut view = live_view(entry, identity);
        view["projectionPending"] = json!(true);
        if entry.shared.life() == Life::Running {
            running += 1;
        }
        views.push(view);
    }
    (views, running)
}

/// The fallback section for a deployment without a durable projection.
///
/// It still refuses to cross a session or a branch: losing the lineage read must not turn the
/// list back into the deployment-wide view it used to be.
fn registry_views(entries: &[Arc<Entry>], identity: &pet_kernel::Identity) -> Vec<Value> {
    entries
        .iter()
        .filter(|entry| {
            entry.owner.session_id == identity.session_id
                && entry.owner.profile_id == identity.profile_id
                && entry.owner.branch_id == identity.branch_id
        })
        .map(|entry| live_view(entry, identity))
        .collect()
}

fn live_entry<'a>(
    entries: &'a [Arc<Entry>],
    identity: &pet_kernel::Identity,
    task_id: &str,
) -> Option<&'a Arc<Entry>> {
    entries.iter().find(|entry| {
        entry.task_id == task_id
            && entry.owner.session_id == identity.session_id
            && entry.owner.profile_id == identity.profile_id
            && entry.owner.branch_id == identity.branch_id
            && lock(&entry.control).scope == OwnerScope::Turn
    })
}

fn live_view(entry: &Entry, viewer: &pet_kernel::Identity) -> Value {
    let mut view = entry_view(entry, Some(viewer));
    view["source"] = json!("live");
    view
}

fn session_service_view(entry: &Entry, viewer: &pet_kernel::Identity) -> Value {
    let mut view = entry_view(entry, Some(viewer));
    view["source"] = json!("session-service");
    view["retainedForSession"] = json!(true);
    view
}

fn history_view(fact: &BranchExecProjectedFact) -> Value {
    json!({
        "taskId": fact.task_id,
        "receipt": exec_receipt(&fact.task_id, fact.revision),
        "revision": fact.revision,
        "state": fact.status,
        "exitCode": fact.exit_code,
        "stopReason": fact.stop_reason,
        "program": fact.program,
        "accepted": fact.accepted,
        "orphaned": fact.orphaned,
        "stdoutRef": fact.stdout_ref,
        "stderrRef": fact.stderr_ref,
        "source": "history",
        "readWith": "blob.read (encoding=base64 for non-UTF8, offset=0)",
    })
}

fn projected_running_view(task_id: &str, revision: u64) -> Value {
    json!({
        "taskId": task_id,
        "receipt": exec_receipt(task_id, revision),
        "revision": revision,
        "state": "running",
        "live": false,
        "source": "history",
        "note": "this branch's canonical history has the run open, but this deployment holds \
                 no live handle for it",
    })
}

fn running_in_views(views: &[Value]) -> usize {
    views
        .iter()
        .filter(|view| view["state"].as_str() == Some("running"))
        .count()
}

fn list_summary(processes: &[Value], session_services: &[Value], branch_id: &str) -> String {
    let mut parts = Vec::new();
    if !processes.is_empty() {
        let lines: Vec<String> = processes.iter().map(view_line).collect();
        parts.push(format!(
            "{} background process(es) in {branch_id}: {}",
            processes.len(),
            lines.join("; ")
        ));
    }
    if !session_services.is_empty() {
        let lines: Vec<String> = session_services.iter().map(view_line).collect();
        parts.push(format!(
            "{} session service(s) kept running: {}",
            session_services.len(),
            lines.join("; ")
        ));
    }
    if parts.is_empty() {
        format!("no background process is registered for {branch_id} or its session")
    } else {
        parts.join("; ")
    }
}

fn view_line(view: &Value) -> String {
    let task_id = view["taskId"].as_str().unwrap_or("?");
    let state = view["state"].as_str().unwrap_or("unknown");
    let program = view["program"].as_str().unwrap_or("unknown");
    match view["pid"].as_u64() {
        Some(pid) => format!("{task_id}: {state} ({program}) pid {pid}"),
        None => format!("{task_id}: {state} ({program})"),
    }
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

/// The explicit lifetime the caller named, if any. No argument means no wall-clock timer.
fn lifetime_argument(arguments: &Value) -> Result<Option<u64>, ToolError> {
    match arguments.get("lifetimeMs") {
        None | Some(Value::Null) => Ok(None),
        Some(value) => match value.as_u64() {
            Some(ms) if (1..=BACKGROUND_LIFETIME_MAX_MS).contains(&ms) => Ok(Some(ms)),
            _ => Err(ToolError::invalid_input(format!(
                "lifetimeMs must be a whole number of milliseconds between 1 and \
                 {BACKGROUND_LIFETIME_MAX_MS}; it is {value}. A value outside the range is \
                 refused; omit lifetimeMs to run until the process's owner ends"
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
            let (entries, closing): (Vec<_>, Vec<ClosingRecord>) = {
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
                let closing: Vec<ClosingRecord> = self
                    .processes
                    .closing_records()
                    .into_iter()
                    .filter(|record| {
                        record.owner.profile_id == identity.profile_id
                            && record.owner.session_id == identity.session_id
                            && record.owner.branch_id == identity.branch_id
                            && record.owner.turn_id == identity.turn_id
                            && record.scope == OwnerScope::Turn
                    })
                    .collect();
                (owned, closing)
            };
            let deadline = Instant::now() + self.processes.timings().stop_confirm;
            while (entries.iter().any(|entry| {
                !entry.shared.finished.load(Ordering::SeqCst)
                    || !lock(&entry.shared.stdout).complete
                    || !lock(&entry.shared.stderr).complete
            }) || closing.iter().any(|record| {
                !record.shared.finished.load(Ordering::SeqCst)
                    || !lock(&record.shared.stdout).complete
                    || !lock(&record.shared.stderr).complete
            })) && Instant::now() < deadline
            {
                tokio::time::sleep(POLL_INTERVAL).await;
            }
            let mut pending = Vec::new();
            let report = |task_id: &str, shared: &Shared, pending: &mut Vec<String>| {
                if !shared.finished.load(Ordering::SeqCst) || shared.active() != 0 {
                    pending.push(format!(
                        "background process {task_id} has not proven its tree quiescent"
                    ));
                }
                for (stream, capture) in [("stdout", &shared.stdout), ("stderr", &shared.stderr)] {
                    let capture = lock(capture);
                    if !capture.complete || capture.error.is_some() {
                        pending.push(format!(
                            "background process {task_id} {stream} output incomplete: {}",
                            capture
                                .error
                                .as_deref()
                                .unwrap_or("reader has not reached EOF")
                        ));
                    }
                }
            };
            for entry in entries {
                report(&entry.task_id, &entry.shared, &mut pending);
            }
            for record in closing {
                if record.shared.closing_converged() {
                    continue;
                }
                report(&record.task_id, &record.shared, &mut pending);
            }
            self.processes.prune_closing_now();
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
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES
                as u64,
            approval_requirement: ApprovalRequirement::Always,
            description: "Start one program with args (no shell composition) in background; \
                          returns `taskId`. Use for work past one answer: server, long build, \
                          watcher. Owned by this turn: cancel/end stops whole process tree; a \
                          later turn's first `exec.start` stops earlier leftovers. No implicit \
                          lifetime: without `lifetimeMs` runs until owner ends (turn \
                          end/cancel, session end, explicit stop, product exit). Outliving turn \
                          is user's decision: `keepAlive: \"request\"` makes page offer \"keep \
                          running\" until user stop/session end/product exit. Explicit \
                          `lifetimeMs` bounds absolutely even if user keeps it running. All \
                          `exec.run` guards apply: args read same; fence over dir and locations \
                          args name; disk/home searches refused pointing to fs.search/fs.glob. \
                          Read output via exec.list/exec.stop: capture cap 1 MiB/stream, \
                          omitted preview bytes reported; full stream as ordered log chunks + \
                          one complete blobRef. Not a sandbox: runs as your user."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["program"],
                "properties": {
                    "program": {
                        "type": "string",
                        "description": "Program to start. Interpreter needs human approval, as \
                                        for exec.run."
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "One per argument, verbatim: nothing split, joined or \
                                        dropped."
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Absolute directory; default turn workspace. Outside \
                                        refused unless tier reaches this machine."
                    },
                    "lifetimeMs": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": BACKGROUND_LIFETIME_MAX_MS,
                        "description": format!(
                            "Optional absolute lifetime ms, 1 to \
                             {BACKGROUND_LIFETIME_MAX_MS}; omitted = no timer (runs until turn \
                             end/cancel, session end, user stop, product exit). Out-of-range \
                             refused. Explicit lifetime stays if user keeps it running."
                        )
                    },
                    "keepAlive": {
                        "type": "string",
                        "enum": ["request"],
                        "description": "Request page's \"keep running\" option; a request, not \
                                        a grant: turn still owns the process and this call \
                                        never extends a lifetime."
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
            let (args, _) =
                match crate::exec_arguments(&prepared.arguments, self.descriptor().timeout_ms) {
                    Ok(read) => read,
                    Err(error) => return ToolExecution::not_started(error.class, &error.message),
                };
            let lifetime_ms = match lifetime_argument(&prepared.arguments) {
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
            let (entry, fact) = match self.processes.start(
                SpawnSpec {
                    program: exec.program.clone(),
                    resolved: program.clone(),
                    args: args.clone(),
                    cwd: cwd.clone(),
                    turn: turn.clone(),
                    owner: ctx.identity.clone(),
                    lifetime_ms,
                    keep_alive_requested,
                },
                cancel.clone(),
            ) {
                Ok(started) => started,
                Err(failure) => return refused_start(&failure),
            };
            let deadline = match lifetime_ms {
                Some(lifetime_ms) => format!("for at most {lifetime_ms} ms"),
                None => "with no explicit lifetime: it runs until its turn ends, the session \
                         ends, the user stops it, or the product exits"
                    .to_string(),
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
            if !fact.published {
                // The started fact is durable and a publish step earlier in the branch is
                // still refused, so the run is real but not visible to a reader yet. Saying
                // so is the difference between "wait will answer late" and "wait looks broken".
                execution.summary.push_str(
                    "; its start fact is durable but not yet visible on the branch, so a wait answers once the earlier record's publish succeeds",
                );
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
            description: "List background processes: id, state \
                          (running/exited/stopped/unknown), pid, tree count, bounded capture. \
                          `activeProcesses` null when tree can't be enumerated — unknown, not \
                          zero. Reading stops nothing, even earlier turns' processes. \
                          `ownerScope` marks this/earlier turn/user keep-running; \
                          `stdout.chunks`/`stderr.chunks` give full stream as ordered blob refs, \
                          preview bounded."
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
            // A read is a read: this used to reclaim an earlier turn's processes as a side
            // effect, which made "what is running?" a question that stopped things. Reclaiming
            // now happens where a new process is admitted (`exec.start`).
            let identity = &ctx.identity;
            let entries = self.processes.snapshot();
            let (processes, branch_running, session_services, history_source, projection_error) =
                match self.processes.branch_state(identity) {
                    Ok(Some(state)) => {
                        let services: Vec<Arc<Entry>> = entries
                            .iter()
                            .filter(|entry| {
                                entry.owner.session_id == identity.session_id
                                    && entry.owner.profile_id == identity.profile_id
                                    && entry.shared.life() == Life::Running
                                    && lock(&entry.control).scope == OwnerScope::Session
                            })
                            .cloned()
                            .collect();
                        let (views, running) = branch_views(&entries, identity, &state, &services);
                        (views, running, services, "lineage", None)
                    }
                    // No durable projection in this deployment (an in-memory unit-test
                    // registry). Scope the fallback to the branch so the list still cannot
                    // cross into a sibling branch or another session.
                    Ok(None) => {
                        let views = registry_views(&entries, identity);
                        let running = running_in_views(&views);
                        (views, running, Vec::new(), "live-registry", None)
                    }
                    Err(error) => {
                        let views = registry_views(&entries, identity);
                        let running = running_in_views(&views);
                        (views, running, Vec::new(), "live-registry", Some(error))
                    }
                };
            let session_service_count = session_services.len();
            let service_views: Vec<Value> = session_services
                .iter()
                .map(|entry| session_service_view(entry, identity))
                .collect();
            let running = branch_running + session_service_count;
            let summary = list_summary(&processes, &service_views, &identity.branch_id);
            let mut execution = started_execution(Outcome::Succeeded, None, summary);
            let mut details = json!({
                "processes": processes,
                "sessionServices": service_views,
                "branchId": identity.branch_id,
                "sessionId": identity.session_id,
                "historySource": history_source,
                "captureLimitBytes": BACKGROUND_CAPTURE_BYTES,
                "chunkBytes": BACKGROUND_LOG_CHUNK_BYTES,
                "maxProcesses": MAX_BACKGROUND_PROCESSES,
                "branchRunningCount": branch_running,
                "sessionServiceCount": session_service_count,
                // Turn quiescence and deployment quiescence are different facts: a retained
                // service keeps running after its turn is over, and this is where that shows.
                "runningCount": running,
                "quiescent": running == 0,
                // Durable facts this registry still owes, or conflicts it resolved explicitly.
                "journalDebt": self.processes.journal_debt(),
            });
            if let Some(error) = projection_error {
                details["projectionError"] = json!(error);
            }
            execution.details = Some(details);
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
            description: "Stop one background process by task id, reporting how it ended: whole \
                          process tree terminated; answer gives processes left plus bounded \
                          capture. A user-kept process stops the same way — keeping it running \
                          never makes it unstoppable. Unknown id refused with running ids, not \
                          treated as stopped."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId"],
                "properties": {
                    "taskId": {
                        "type": "string",
                        "description": "id from exec.start (e.g. bg-1)."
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
            let actor = ctx.identity.clone();
            // The model's stop and the page's stop are one decision with one record-first
            // contract: a refusal changes nothing and is reported as a failure, never success.
            let (entry, duplicate, was_running) =
                match self
                    .processes
                    .stop_decide(&task_id, &actor, None, "exec.stop")
                {
                    Ok(outcome) => outcome,
                    Err(ControlRefusal::UnknownTask { running, .. }) => {
                        let known = if running.is_empty() {
                            "none is running".to_string()
                        } else {
                            format!("running: {}", running.join(", "))
                        };
                        return refuses(
                            ErrorClass::NotFound,
                            format!("there is no background process {task_id:?} ({known})"),
                        );
                    }
                    Err(ControlRefusal::NotOwner { .. }) => {
                        return refuses(
                            ErrorClass::NotFound,
                            format!(
                                "background process {task_id} belongs to another session; this \
                                 session cannot stop it"
                            ),
                        );
                    }
                    Err(ControlRefusal::NotRecorded { error, .. }) => {
                        let state = self.processes.get(&task_id).map(|entry| {
                            (
                                entry.shared.stopping() || entry.shared.life() != Life::Running,
                                entry.shared.life() != Life::Running
                                    && entry.shared.finished.load(Ordering::SeqCst),
                            )
                        });
                        let (partial, quiescent) = state.unwrap_or((false, true));
                        let summary = if partial {
                            format!(
                                "the stop of background process {task_id} is already in effect, \
                                 but its record could not be written ({error}); this is only a \
                                 partial failure"
                            )
                        } else {
                            ControlRefusal::NotRecorded {
                                task_id: task_id.clone(),
                                error: error.clone(),
                            }
                            .message()
                        };
                        let mut execution = started_execution(
                            Outcome::Failed,
                            Some(ErrorClass::InternalError),
                            summary,
                        );
                        execution.side_effect_started = partial;
                        execution.execution_quiescent = quiescent;
                        let mut details = ControlRefusal::NotRecorded { task_id, error }.to_value();
                        details["partial"] = json!(partial);
                        details["applied"] = json!(false);
                        execution.details = Some(details);
                        return execution;
                    }
                    Err(refusal) => {
                        return refuses(ErrorClass::InternalError, refusal.message());
                    }
                };
            let stopped = was_running;
            let view = entry_view(&entry, Some(&ctx.identity));
            let mut execution = started_execution(
                Outcome::Succeeded,
                None,
                format!(
                    "{}: {}{}",
                    entry.task_id,
                    if duplicate {
                        "stop already recorded"
                    } else if stopped {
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
            execution.side_effect_started = stopped && !duplicate;
            execution.details = Some(view);
            execution
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{mpsc, TryLockError};

    #[test]
    fn service_releases_stdout_before_waiting_on_reason() {
        let processes = Arc::new(BackgroundProcesses::new());
        let identity = pet_kernel::Identity::new(
            "profile:bg",
            "instance:bg",
            1,
            "backend:local-harness",
            "session:bg",
            "branch:main",
        );
        let shared = Shared::new(false, Arc::clone(&processes.changes));
        let entry = Arc::new(Entry {
            task_id: "bg-1".to_string(),
            turn: None,
            owner: identity.clone(),
            program: "cmd".to_string(),
            args: Vec::new(),
            cwd: ".".to_string(),
            resolved: "cmd".to_string(),
            pid: 1,
            started_at: pet_kernel::time::now_rfc3339_millis(),
            started_ms: 0,
            lifetime_ms: None,
            deadline_at: None,
            keep_alive_requested: false,
            control: Mutex::new(Control::new()),
            shared: Arc::clone(&shared),
        });
        lock(&processes.inner)
            .entries
            .insert("bg-1".to_string(), entry);

        let reason_guard = lock(&shared.reason);
        let (at_hook_tx, at_hook_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let (view_tx, view_rx) = mpsc::channel();
        let reader_processes = Arc::clone(&processes);
        let reader_identity = identity.clone();
        let reader = std::thread::spawn(move || {
            set_entry_view_before_reason_hook(move || {
                at_hook_tx.send(()).expect("boundary reached");
                release_rx.recv().expect("boundary released");
            });
            let view = reader_processes.service("bg-1", &reader_identity);
            view_tx.send(view).expect("view sent");
        });

        at_hook_rx
            .recv_timeout(Duration::from_secs(10))
            .expect("reader reaches the pre-reason boundary");
        let stdout_was_free = match shared.stdout.try_lock() {
            Ok(guard) => {
                drop(guard);
                true
            }
            Err(TryLockError::WouldBlock) => false,
            Err(TryLockError::Poisoned(poison)) => {
                drop(poison.into_inner());
                true
            }
        };
        drop(reason_guard);
        release_tx.send(()).expect("release reader hook");
        let view = view_rx
            .recv_timeout(Duration::from_secs(5))
            .expect("reader completes once released")
            .expect("service() succeeds");
        assert_eq!(view["taskId"], json!("bg-1"));
        reader.join().expect("reader joins");
        assert!(
            stdout_was_free,
            "entry_view still holds shared.stdout at the point where it acquires shared.reason"
        );
    }
}
