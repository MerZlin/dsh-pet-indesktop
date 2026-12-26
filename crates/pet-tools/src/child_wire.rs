//! One child process, one line at a time: the transport the long-lived helpers share.
//!
//! Two features in this crate talk to a helper process the *host* declared: the document
//! worker (W14-D3, `doc_worker`) and a third-party MCP server (W15-D4, `mcp`). They speak
//! different protocols and have different lifetimes — one request in and one reply out, versus
//! a connection that stays open — but every way they can go wrong is the same five ways, and
//! those five are what this module owns so there is exactly one implementation of each:
//!
//! * **Nothing inherited.** The child gets `pet_kernel::exec_env::exec_environment()` — the same
//!   allow-list `exec.run` uses — plus, only when the declaration names them, the credentials
//!   the host said this helper needs. A provider key cannot arrive by accident.
//! * **The tree dies with the call.** The child is created suspended inside a Job Object before
//!   it runs (`process_tree`), so a deadline or a cancel reaches everything it started, and
//!   "stopped" means the container reported itself empty rather than "a kill was requested".
//! * **Readers are drained, not abandoned.** Kill first, then reap, then join both pipe readers.
//!   A pipe nobody drains is how a process waits for output it already decided to ignore.
//! * **Output is bounded.** Both streams are read through a ceiling; a helper that writes
//!   without end cannot grow this process's memory, and the answer says it was cut.
//! * **Failure is diagnosed.** "It exited 3 and wrote this" beats "the call failed": every
//!   fault carries the exit code and the bounded tail of stderr.
//!
//! Wire format on both sides is the same: one JSON object per line on stdout, diagnostics on
//! stderr. `doc_worker` reads until its one `reply` line; `mcp::stdio` reads until the line
//! carrying the id it asked about.

use std::io::{Read, Write};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use pet_kernel::CancelToken;

use crate::process_tree::{Attached, ProcessTree};

/// A reader thread's handle, the lines it hands over, and the count of bytes seen on the pipe:
/// one name instead of a tuple every call site has to spell out.
///
/// `observed` counts bytes as they arrive rather than only complete lines, so a caller whose
/// idle window is reset by output growth can see a partial line that has not ended yet.
pub(crate) struct LineReader {
    handle: JoinHandle<(Vec<u8>, bool)>,
    receiver: Receiver<Vec<u8>>,
    observed: Arc<AtomicU64>,
}

/// One byte-stream reader's handle: the bytes it kept and whether it kept all of them.
pub(crate) type ByteReader = JoinHandle<(Vec<u8>, bool)>;

/// A child that could not be started, or that could not be stopped cleanly.
#[derive(Clone, Debug)]
pub(crate) struct SpawnFault {
    pub reason: String,
    /// Whether a process was started (and therefore whether anything has to be reaped).
    pub started: bool,
}

impl SpawnFault {
    fn not_started(reason: impl Into<String>) -> SpawnFault {
        SpawnFault {
            reason: reason.into(),
            started: false,
        }
    }
}

/// Starts `argv` under a Job Object with nothing inherited.
///
/// The argv is used exactly as declared: no shell, no re-splitting, no expansion. `extra_env`
/// is the credential list a declaration may name — it is the only way anything reaches the
/// child beyond the allow-list.
pub(crate) fn spawn_child(
    argv: &[String],
    cwd: Option<&Path>,
    extra_env: &[(String, String)],
) -> Result<(Child, ProcessTree, Option<String>), SpawnFault> {
    let Some((program, rest)) = argv.split_first() else {
        return Err(SpawnFault::not_started(
            "the command is empty; there is nothing to run",
        ));
    };
    let mut command = Command::new(pet_kernel::paths::native_path(program));
    command
        .args(rest)
        // Nothing inherited (the same allow-list `exec.run` uses).
        .env_clear()
        .envs(pet_kernel::exec_env::exec_environment());
    for (name, value) in extra_env {
        command.env(name, value);
    }
    if let Some(cwd) = cwd {
        command.current_dir(cwd);
    }
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let (mut tree, tree_unavailable) = ProcessTree::new();
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(ProcessTree::creation_flags());
    }
    let child = command.spawn().map_err(|error| {
        SpawnFault::not_started(format!(
            "the command could not be started ({error}); it comes from the host's own \
             declaration ({program})"
        ))
    })?;
    match tree.attach(&child) {
        Ok(Attached::InJob) | Ok(Attached::WithoutJob(_)) => {}
        Err(error) => {
            let mut child = child;
            let _ = child.kill();
            let _ = child.wait();
            return Err(SpawnFault {
                reason: format!("{error}; nothing was left running"),
                started: true,
            });
        }
    }
    Ok((child, tree, tree_unavailable))
}

/// Stops a tree and reaps the direct child: kill the container first, then wait for the exit,
/// then wait for the container to report itself empty. Returns the exit code when there is one.
pub(crate) fn stop_tree(child: &mut Child, tree: &ProcessTree) -> Option<i32> {
    if tree.job_assigned() {
        tree.terminate();
    } else {
        let _ = child.kill();
    }
    let reap_deadline = Instant::now() + Duration::from_secs(2);
    let mut exit_code = None;
    while Instant::now() < reap_deadline {
        match child.try_wait() {
            Ok(Some(status)) => {
                exit_code = status.code();
                break;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(_) => break,
        }
    }
    let _ = tree.wait_empty();
    exit_code
}

/// Reads newline-delimited frames from a pipe, bounded.
///
/// A thread, not an `AsyncRead`: the caller polls this channel together with the child, so a
/// helper that goes quiet cannot hold the tool's thread inside a blocking read.
pub(crate) fn spawn_line_reader(
    mut reader: impl Read + Send + 'static,
    limit: usize,
) -> LineReader {
    let (sender, receiver) = mpsc::channel();
    let observed = Arc::new(AtomicU64::new(0));
    let counter = Arc::clone(&observed);
    let handle = std::thread::spawn(move || {
        let mut collected: Vec<u8> = Vec::new();
        let mut pending: Vec<u8> = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut whole = true;
        loop {
            match reader.read(&mut chunk) {
                Ok(0) => break,
                Ok(read) => {
                    counter.fetch_add(read as u64, Ordering::SeqCst);
                    if collected.len() < limit {
                        let room = limit - collected.len();
                        collected.extend_from_slice(&chunk[..read.min(room)]);
                        if read > room {
                            whole = false;
                        }
                    } else {
                        whole = false;
                    }
                    for byte in &chunk[..read] {
                        if *byte == b'\n' {
                            let line = std::mem::take(&mut pending);
                            let _ = sender.send(line);
                        } else if *byte != b'\r' {
                            pending.push(*byte);
                        }
                    }
                }
                Err(_) => {
                    whole = false;
                    break;
                }
            }
        }
        if !pending.is_empty() {
            let _ = sender.send(pending);
        }
        (collected, whole)
    });
    LineReader {
        handle,
        receiver,
        observed,
    }
}

/// Reads a byte stream to its end, keeping at most `limit` bytes.
pub(crate) fn spawn_byte_reader(
    mut reader: impl Read + Send + 'static,
    limit: usize,
) -> ByteReader {
    std::thread::spawn(move || {
        let mut collected: Vec<u8> = Vec::new();
        let mut chunk = [0u8; 4096];
        let mut whole = true;
        loop {
            match reader.read(&mut chunk) {
                Ok(0) => break,
                Ok(read) => {
                    if collected.len() < limit {
                        let room = limit - collected.len();
                        collected.extend_from_slice(&chunk[..read.min(room)]);
                        if read > room {
                            whole = false;
                        }
                    } else {
                        whole = false;
                    }
                }
                Err(_) => {
                    whole = false;
                    break;
                }
            }
        }
        (collected, whole)
    })
}

/// Joins a line reader, keeping the bytes it collected for diagnostics.
pub(crate) fn drain_line_reader(reader: Option<LineReader>) -> (Vec<u8>, bool) {
    reader
        .map(|lines| {
            let (bytes, whole) = lines.handle.join().unwrap_or_else(|_| (Vec::new(), false));
            // Anything after the last line we acted on is not ours to interpret; keep it for
            // diagnostics only.
            drop(lines.receiver);
            (bytes, whole)
        })
        .unwrap_or((Vec::new(), true))
}

/// Joins a byte reader, keeping the bytes it collected for diagnostics.
pub(crate) fn drain_byte_reader(reader: Option<ByteReader>) -> (Vec<u8>, bool) {
    reader
        .map(|handle| handle.join().unwrap_or_else(|_| (Vec::new(), false)))
        .unwrap_or((Vec::new(), true))
}

/// The last `limit` characters of `bytes`, trimmed — what a helper said before it died.
pub(crate) fn tail_text(bytes: &[u8], limit: usize) -> String {
    let text = String::from_utf8_lossy(bytes);
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let count = trimmed.chars().count();
    if count <= limit {
        return trimmed.to_string();
    }
    trimmed
        .chars()
        .skip(count - limit)
        .collect::<String>()
        .trim_start()
        .to_string()
}

/// How `read_frame_wait` decides the helper has stopped being worth waiting for.
enum FrameWait {
    /// A fixed time by which the caller needed its answer.
    Absolute(Instant),
    /// An inactivity window reset by stdout growth, with an optional absolute deadline over it.
    Idle {
        window: Duration,
        absolute_deadline: Option<Instant>,
        last_activity: Instant,
        last_bytes: u64,
    },
}

impl FrameWait {
    fn expired_reason(&mut self, observed_bytes: u64, elapsed_ms: u64) -> Option<String> {
        match self {
            FrameWait::Absolute(deadline) => (Instant::now() >= *deadline).then(|| {
                format!(
                    "the helper did not answer in time and was stopped ({elapsed_ms} ms since it \
                     started)"
                )
            }),
            FrameWait::Idle {
                window,
                absolute_deadline,
                last_activity,
                last_bytes,
            } => {
                if observed_bytes > *last_bytes {
                    *last_bytes = observed_bytes;
                    *last_activity = Instant::now();
                }
                if let Some(deadline) = absolute_deadline {
                    if Instant::now() >= *deadline {
                        return Some(format!(
                            "the helper exceeded its explicit deadline and was stopped ({elapsed_ms} \
                             ms since it started)"
                        ));
                    }
                }
                (last_activity.elapsed() >= *window).then(|| {
                    format!(
                        "the helper produced no progress for {} ms and was stopped ({elapsed_ms} ms \
                         since it started)",
                        window.as_millis()
                    )
                })
            }
        }
    }
}

/// Why a frame could not be read.
#[derive(Clone, Debug)]
pub(crate) enum WireFault {
    /// The turn was cancelled while waiting.
    Cancelled(String),
    /// The deadline passed with no frame.
    Timeout(String),
    /// The child is gone (or its stdout ended) without the frame we needed.
    Closed(String),
    /// Writing the request failed.
    Write(String),
}

impl WireFault {
    pub(crate) fn reason(&self) -> &str {
        match self {
            WireFault::Cancelled(reason)
            | WireFault::Timeout(reason)
            | WireFault::Closed(reason)
            | WireFault::Write(reason) => reason,
        }
    }
}

/// A live child process with line framing, a deadline, a cancel token and a bounded tail.
///
/// Long-lived on purpose: an MCP connection answers many requests. `read_frame` is the only
/// place that decides "this helper stopped answering", so a deadline and a cancel are honoured
/// the same way for a one-shot request and for the fortieth call on one connection.
pub(crate) struct ChildWire {
    child: Child,
    tree: ProcessTree,
    tree_unavailable: Option<String>,
    lines: Option<LineReader>,
    stderr: Option<ByteReader>,
    stdout_bytes: Vec<u8>,
    stderr_tail: Vec<u8>,
    exit_code: Option<i32>,
    request_limit_bytes: usize,
    started_at: Instant,
}

impl ChildWire {
    /// Spawns the helper and starts both readers.
    pub(crate) fn open(
        argv: &[String],
        cwd: Option<&Path>,
        extra_env: &[(String, String)],
        stdout_limit: usize,
        stderr_limit: usize,
        request_limit_bytes: usize,
    ) -> Result<ChildWire, SpawnFault> {
        let (mut child, tree, tree_unavailable) = spawn_child(argv, cwd, extra_env)?;
        let lines = child
            .stdout
            .take()
            .map(|stdout| spawn_line_reader(stdout, stdout_limit));
        let stderr = child
            .stderr
            .take()
            .map(|stderr| spawn_byte_reader(stderr, stderr_limit));
        Ok(ChildWire {
            child,
            tree,
            tree_unavailable,
            lines,
            stderr,
            stdout_bytes: Vec::new(),
            stderr_tail: Vec::new(),
            exit_code: None,
            request_limit_bytes,
            started_at: Instant::now(),
        })
    }

    /// Writes one request line. A request over the declared ceiling is refused rather than cut
    /// (a cut JSON line is a protocol error the helper cannot report sanely).
    pub(crate) fn write_line(&mut self, line: &[u8]) -> Result<(), WireFault> {
        if line.len() > self.request_limit_bytes {
            return Err(WireFault::Write(format!(
                "the request is {} bytes, over the {}-byte protocol limit; it cannot be sent",
                line.len(),
                self.request_limit_bytes
            )));
        }
        let Some(stdin) = self.child.stdin.as_mut() else {
            return Err(WireFault::Write(
                "the helper's stdin is already closed, so no further request can be sent"
                    .to_string(),
            ));
        };
        stdin
            .write_all(line)
            .and_then(|()| stdin.write_all(b"\n"))
            .and_then(|()| stdin.flush())
            .map_err(|error| {
                WireFault::Write(format!(
                    "the request could not be written to the helper ({error}); it may have \
                     exited"
                ))
            })
    }

    /// Closes the helper's stdin, which is how a one-request helper learns there is no more.
    ///
    /// The document worker's loop ends at end-of-input, so leaving the write end open would make
    /// a helper that already answered wait for ever — and then be killed instead of exiting,
    /// which would turn its own exit code into "we shot it". An MCP session keeps the pipe open
    /// on purpose: it is a conversation.
    pub(crate) fn close_stdin(&mut self) {
        self.child.stdin.take();
    }

    /// Waits for the next frame under an absolute deadline.
    ///
    /// `Ok(Some(line))` is a frame; `Ok(None)` is "the helper will not send another" (its stdout
    /// ended, or it exited) — the caller turns that into a diagnosis. `Err` is a cancel, a
    /// deadline or a write fault, and the child is already stopped when it is returned.
    pub(crate) fn read_frame(
        &mut self,
        deadline: Instant,
        cancel: &CancelToken,
    ) -> Result<Option<Vec<u8>>, WireFault> {
        self.read_frame_wait(FrameWait::Absolute(deadline), cancel)
    }

    /// Waits for the next frame with the deadline reset by observed progress.
    ///
    /// The idle window restarts whenever stdout bytes arrive or a frame is returned; a caller
    /// that uses this for a long parse can keep the helper alive across any number of quiet
    /// pauses shorter than `idle`. An optional absolute deadline still bounds the whole call.
    pub(crate) fn read_frame_with_idle(
        &mut self,
        idle: Duration,
        absolute_deadline: Option<Instant>,
        cancel: &CancelToken,
    ) -> Result<Option<Vec<u8>>, WireFault> {
        let last_bytes = self.observed_stdout_bytes();
        self.read_frame_wait(
            FrameWait::Idle {
                window: idle,
                absolute_deadline,
                last_activity: Instant::now(),
                last_bytes,
            },
            cancel,
        )
    }

    fn read_frame_wait(
        &mut self,
        mut wait: FrameWait,
        cancel: &CancelToken,
    ) -> Result<Option<Vec<u8>>, WireFault> {
        loop {
            if let Some(lines) = self.lines.as_ref() {
                match lines.receiver.recv_timeout(Duration::from_millis(20)) {
                    Ok(line) => return Ok(Some(line)),
                    Err(RecvTimeoutError::Timeout) => {}
                    Err(RecvTimeoutError::Disconnected) => {
                        self.collect_stderr_tail();
                        return Ok(None);
                    }
                }
            } else {
                self.collect_stderr_tail();
                return Ok(None);
            }
            match self.child.try_wait() {
                Ok(Some(_)) => {
                    // The pipe may still hold the last line; the reader thread hands it over
                    // and then disconnects, so one more drain pass is enough.
                    if let Some(lines) = self.lines.as_ref() {
                        if let Ok(line) = lines.receiver.try_recv() {
                            return Ok(Some(line));
                        }
                    }
                    self.collect_stderr_tail();
                    return Ok(None);
                }
                Ok(None) => {}
                Err(error) => {
                    let reason = format!("waiting for the helper failed: {error}");
                    self.stop();
                    return Err(WireFault::Closed(reason));
                }
            }
            if cancel.is_cancelled() {
                let reason = "the helper and everything it started were stopped because the turn \
                              was cancelled"
                    .to_string();
                self.stop();
                return Err(WireFault::Cancelled(reason));
            }
            let elapsed_ms = self.started_at.elapsed().as_millis() as u64;
            let observed = self.observed_stdout_bytes();
            if let Some(reason) = wait.expired_reason(observed, elapsed_ms) {
                self.stop();
                return Err(WireFault::Timeout(reason));
            }
        }
    }

    /// Bytes read from the helper's stdout so far, including an incomplete line.
    pub(crate) fn observed_stdout_bytes(&self) -> u64 {
        self.lines
            .as_ref()
            .map(|lines| lines.observed.load(Ordering::SeqCst))
            .unwrap_or(self.stdout_bytes.len() as u64)
    }

    /// Finished with its work: let the helper end on its own, then make sure nothing is left.
    ///
    /// This is the reply path. A helper that answered and then exits is a helper whose exit code
    /// means something (it is the helper's own word about its run); terminating it first would
    /// replace that with "we killed it", which is a different fact. The bounded wait is short on
    /// purpose: a helper that answers and then lingers is still stopped.
    pub(crate) fn finish(&mut self) {
        let deadline = Instant::now() + Duration::from_millis(1_000);
        loop {
            match self.child.try_wait() {
                Ok(Some(status)) => {
                    if self.exit_code.is_none() {
                        self.exit_code = status.code();
                    }
                    break;
                }
                Ok(None) => {
                    if Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(20));
                }
                Err(_) => break,
            }
        }
        self.stop();
    }

    /// Stops the whole tree, reaps it, and drains both readers. Repeated calls are harmless.
    pub(crate) fn stop(&mut self) {
        if self.exit_code.is_none() {
            self.exit_code = self
                .child
                .try_wait()
                .ok()
                .flatten()
                .and_then(|status| status.code());
        }
        let reaped = stop_tree(&mut self.child, &self.tree);
        if self.exit_code.is_none() {
            self.exit_code = reaped;
        }
        let (bytes, _whole) = drain_line_reader(self.lines.take());
        if self.stdout_bytes.is_empty() {
            self.stdout_bytes = bytes;
        }
        let (stderr, _) = drain_byte_reader(self.stderr.take());
        if !stderr.is_empty() {
            self.stderr_tail = stderr;
        }
    }

    /// Reads whatever the stderr reader has when the process ended on its own.
    fn collect_stderr_tail(&mut self) {
        if self.stderr.is_none() {
            return;
        }
        // The reader thread ends when the pipe closes, which is what "the child exited" means;
        // joining it here therefore returns rather than blocks.
        let (stderr, _) = drain_byte_reader(self.stderr.take());
        if !stderr.is_empty() {
            self.stderr_tail = stderr;
        }
    }

    /// The last words of a helper that failed, for the diagnosis.
    pub(crate) fn stderr_tail_text(&self, limit: usize) -> String {
        tail_text(&self.stderr_tail, limit)
    }

    /// How long this connection has existed.
    pub(crate) fn age(&self) -> Duration {
        self.started_at.elapsed()
    }

    /// The exit code of a helper that ended on its own, once it has been reaped.
    pub(crate) fn exit_code(&self) -> Option<i32> {
        self.exit_code
    }

    /// Whether the process tree could not be enumerated on this platform, and why.
    pub(crate) fn tree_unavailable(&self) -> Option<&str> {
        self.tree_unavailable.as_deref()
    }

    /// The bytes the helper wrote to stdout that were not consumed as frames.
    pub(crate) fn stdout_bytes(&self) -> &[u8] {
        &self.stdout_bytes
    }
}

impl Drop for ChildWire {
    fn drop(&mut self) {
        // A dropped connection is a stopped connection: leaving a third-party server running
        // after the harness stopped using it is exactly the leak the Job Object is here to
        // prevent.
        if self.child.try_wait().ok().flatten().is_none() {
            self.stop();
        }
    }
}
