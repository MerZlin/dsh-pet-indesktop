//! The independent verifier: a separate process produces the evidence.
//!
//! A turn cannot claim completion on the model's word. This verifier runs the
//! declared command in a child process, captures its output and exit code, reads
//! the expected artifact itself and hashes it, and emits a
//! `g1-verification-v1` record whose `verifier.independence` is
//! `separate_process`. If the command cannot run, the verdict is `inconclusive` —
//! never `verified`.
//!
//! The command is bounded: a check that never returns used to hold the whole
//! verification open with no deadline of its own, which made "the verifier is
//! still running" indistinguishable from "the turn is stuck". A run past its
//! deadline is terminated (the whole process tree where the platform allows it)
//! and reported as `failed`, never as `verified`.
//!
//! What the command *said* is part of the record. A finding that reads `exit 1,
//! 3950 byte(s) of stdout` tells the one actor who can fix the work nothing, so the
//! diagnostic lines of both captured streams are written into the `command_output`
//! evidence, bounded to [`CAPTURE_CHARS`] per stream and with credential-shaped text
//! redacted by the shared [`pet_kernel::redact::redact_secrets`]. Nothing is read from
//! the environment to do it and no second command is run: it is the text this process
//! already captured, and [`selected_stream`] is how a reader gets the part that explains
//! the failure (stdout, or stderr when stdout is empty).
//!
//! Three rules keep that capture from becoming a hole of its own:
//!
//! * **Bounded while reading.** The pipes are drained as the child writes, in fixed
//!   chunks, so a command that prints gigabytes finishes instead of blocking on a full
//!   pipe — and it never costs more than [`CAPTURE_BYTES_PER_STREAM`] per stream or
//!   [`CAPTURE_BYTES_TOTAL`] for both. Past that ceiling the bytes are read and thrown
//!   away, and the run is reported as *not a pass* even when it exited 0: a check whose
//!   output could not be inspected is not evidence of anything.
//! * **Chosen by content.** The kept text is not the head of the stream but the lines
//!   that say something did not pass, plus the lines around them (the same chooser the
//!   loop's quote uses, [`crate::failure_focused_window`]), because a check that prints
//!   one block per artifact puts its failures behind a long block of passes. A stream
//!   with no failure marker in it keeps its head, exactly as before.
//! * **No credentials in the child's environment.** Every variable spelled like a
//!   credential is removed from the verification child — the harness's own key, the
//!   providers' keys ([`VERIFICATION_ENV_DENYLIST`]), and every name the shared rule calls
//!   credential-shaped, `…_SECRET`, `…_TOKEN`, `…_APIKEY` and a bare `KUBECONFIG` among them
//!   (see [`is_denied_env`], which asks [`pet_kernel::exec_env::is_credential_shaped`]
//!   rather than restating the tables) — so a check that prints its environment cannot put a
//!   key into the record, the follow-up or the next prompt. Everything else, `PATH`
//!   included, is inherited unchanged.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use pet_kernel::artifacts::{
    ArtifactManifest, ArtifactReport, ArtifactStatus, ARTIFACT_SCOPE_NOTE, ARTIFACT_WIRE_VERSION,
};
use pet_kernel::canonical::{canonicalize, is_digest, sha256_digest};
use pet_kernel::event::{Verdict, VerifierIndependence};
use pet_kernel::ports::{BoxFut, VerificationOutcome, Verifier, VerifyContext, VerifySpec};
use pet_kernel::time::now_rfc3339_millis;
use serde_json::{json, Value};

pub const VERIFIER_ID: &str = "pet-harness/process-verifier";
/// Bumped whenever what the record means changes: two verdicts carrying the same number have to
/// mean the same thing.
///
/// * 4 — the bounded, failure-focused child: streaming byte ceilings, content-chosen capture,
///   and an environment scrub whose shape rule still let `MYTOOL_APIKEY` and a bare `KUBECONFIG`
///   through to the check.
/// * 5 — the scrub became a refusal instead of a table of allowances: the child asks
///   [`pet_kernel::exec_env::is_credential_shaped`] (`is_denied_env`), so a name an `exec.run`
///   child is refused for its shape is refused here too. Same record shape, different meaning
///   for a check that reads its environment.
pub const VERIFIER_VERSION: &str = "5";

/// Environment override for the verifier's own deadline.
pub const VERIFIER_TIMEOUT_ENV: &str = "PET_VERIFIER_TIMEOUT_MS";
/// Long enough for a real test suite, short enough that a hung command cannot
/// hold a turn open indefinitely.
pub const DEFAULT_VERIFIER_TIMEOUT_MS: u64 = 120_000;
/// A zero timeout would make every verification fail; an unbounded one is what
/// this whole change exists to remove.
pub const MIN_VERIFIER_TIMEOUT_MS: u64 = 250;
pub const MAX_VERIFIER_TIMEOUT_MS: u64 = 3_600_000;
/// How long to keep waiting for the pipe readers after the child is gone. A
/// grandchild that survived on a platform without tree termination can hold the
/// pipes forever; the record then says the capture is partial instead of hanging.
const OUTPUT_DRAIN_MS: u64 = 1_000;
/// How much of one stream is written into the verification result, in characters.
///
/// A check's diagnostic is rarely at the very front (a toolchain prints what it is doing
/// before it says what it found), so the text kept is chosen by what the lines say: the
/// lines carrying a failure marker first, with their context, then the head filling
/// whatever the failing lines leave. A stream with no marker at all keeps its head, which
/// is what this used to be. The whole record is also capped at 4096 characters by
/// `verification.schema.json`, and two streams at this size plus the header stay well
/// inside it.
pub const CAPTURE_CHARS: usize = 1_200;
/// How many bytes of one stream are read and kept, before the rest is drained and
/// discarded.
///
/// A check that prints a gigabyte has, in practice, gone wrong: it either loops or is
/// dumping a file. Holding that in memory is how a verification turned into an
/// out-of-memory kill, and the deadline alone does not help — a fast writer can outrun it.
/// Four megabytes is deliberately generous for a real suite's verbose failure output, and
/// still small enough that no command's output decides how much this process holds.
pub const CAPTURE_BYTES_PER_STREAM: usize = 4 << 20;
/// The aggregate ceiling over both streams: what the capture may cost in total, however
/// the two streams divide it. Reaching it is reported, and it never makes a run pass.
pub const CAPTURE_BYTES_TOTAL: usize = 8 << 20;
/// One read from a child's pipe. Everything is drained in chunks of this size, so the
/// bytes past the ceiling are read and dropped instead of being accumulated.
const READ_CHUNK_BYTES: usize = 8 * 1024;
/// 一条此刻没有东西可读的管道，读者隔多久再看一眼，单位毫秒。
///
/// 等待必须可以被中断——问询存在的意义就在这里——所以安静的管道每过这么久只花一次唤醒，
/// 而不是让一个线程停在 `read` 里。
const PIPE_WAIT_MS: u64 = 10;
/// 读者被告知停下之后，还能用多久收尾，单位毫秒。
///
/// 它要做的只是把手上那一次读做完、丢掉管道，远在宽限期之内；宽限期存在的理由是让步：
/// 万一它收不了尾，记录说的是"仍存活"，而不是一直等下去。
const READER_STOP_MS: u64 = 250;

/// The variables no verification child inherits.
///
/// The product's own key is the harness's credential: a check runs the workspace's own
/// tooling and has no business with it. The providers' keys are the same argument one
/// step out — a check that dumps its environment would otherwise put a key into the
/// record, the follow-up and the next prompt. Removing them costs the check nothing it
/// needs (its PATH, its workspace, its own variables are all still inherited), and
/// [`pet_kernel::exec_env::is_credential_shaped`] catches the names nobody listed here,
/// including whatever an operator picked with `--api-key-env`.
pub const VERIFICATION_ENV_DENYLIST: &[&str] = &[
    "DSH_PET_HARNESS_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
];

/// Whether a variable name is one a check may not see.
///
/// Names are compared case-insensitively (Windows environment blocks are), by exact name
/// for the ones this product knows, and for the rest by
/// [`pet_kernel::exec_env::is_credential_shaped`] — the same predicate the `exec.run` child
/// is built from. The suffix and exact-name tables are deliberately **not** restated here:
/// a second copy is how a check came to be handed `MYTOOL_APIKEY` and `KUBECONFIG` while a
/// tool child was refused them.
///
/// The asymmetry that remains is one-directional and deliberate: this function may refuse
/// more than that predicate (it adds the names this product and its providers use), never
/// less.
fn is_denied_env(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    VERIFICATION_ENV_DENYLIST.contains(&upper.as_str())
        || pet_kernel::exec_env::is_credential_shaped(name)
}

fn configured_timeout_ms() -> u64 {
    std::env::var(VERIFIER_TIMEOUT_ENV)
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(|value| value.clamp(MIN_VERIFIER_TIMEOUT_MS, MAX_VERIFIER_TIMEOUT_MS))
        .unwrap_or(DEFAULT_VERIFIER_TIMEOUT_MS)
}

#[derive(Clone, Debug)]
pub struct ProcessVerifier {
    timeout_ms: u64,
    max_output_bytes: u64,
}

impl Default for ProcessVerifier {
    fn default() -> Self {
        ProcessVerifier::new()
    }
}

impl ProcessVerifier {
    /// Uses the configured deadline: `PET_VERIFIER_TIMEOUT_MS` when set, else
    /// [`DEFAULT_VERIFIER_TIMEOUT_MS`].
    pub fn new() -> ProcessVerifier {
        ProcessVerifier {
            timeout_ms: configured_timeout_ms(),
            max_output_bytes: CAPTURE_BYTES_TOTAL as u64,
        }
    }

    pub fn with_timeout_ms(timeout_ms: u64) -> ProcessVerifier {
        ProcessVerifier {
            timeout_ms: timeout_ms.clamp(MIN_VERIFIER_TIMEOUT_MS, MAX_VERIFIER_TIMEOUT_MS),
            max_output_bytes: CAPTURE_BYTES_TOTAL as u64,
        }
    }

    pub fn with_max_output_bytes(mut self, max_output_bytes: u64) -> Self {
        self.max_output_bytes = max_output_bytes.min(CAPTURE_BYTES_TOTAL as u64);
        self
    }

    pub fn timeout_ms(&self) -> u64 {
        self.timeout_ms
    }
}

impl Verifier for ProcessVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        let timeout_ms = self.timeout_ms;
        let max_output_bytes = self.max_output_bytes;
        Box::pin(async move { run_verification(ctx, timeout_ms, max_output_bytes) })
    }
}

/// How the process tree ended when the deadline passed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TreeTermination {
    /// The command finished on its own; nothing needed killing.
    NotNeeded,
    /// `taskkill /T /F` reported success: the tree is gone.
    TreeKilled,
    /// Only the direct child could be killed. A grandchild may still be running,
    /// and the record says so.
    ChildOnly,
    /// The kill itself failed, so the child's fate is unknown.
    Failed,
}

impl TreeTermination {
    fn as_str(self) -> &'static str {
        match self {
            TreeTermination::NotNeeded => "not_needed",
            TreeTermination::TreeKilled => "taskkill_tree",
            TreeTermination::ChildOnly => "child_only",
            TreeTermination::Failed => "failed",
        }
    }
}

/// What one bounded run produced: the bounded capture of each stream, what the child
/// actually wrote, and how it ended.
struct BoundedRun {
    exit_code: Option<i64>,
    /// What was kept of each stream, and what the child actually wrote.
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    stdout_total_bytes: usize,
    stderr_total_bytes: usize,
    stdout_dropped: usize,
    stderr_dropped: usize,
    timed_out: bool,
    tree_termination: TreeTermination,
    output_complete: bool,
    /// 本次运行结束时仍活着的读者线程数。0 表示两条流都已被关停并 join（管道随之关闭，
    /// 这次运行没有在进程里留下任何东西）；非 0 是"还在跑"的实话，会被写进记录。
    readers_alive: u32,
}

/// The command's two streams, as the result records them: bounded to the head,
/// redacted, and separable again by whoever reads the record.
///
/// The verification contract's `evidenceItem` is closed (`additionalProperties: false`)
/// and its only free-text field is `summary`, so both streams live inside the
/// `command_output` summary behind markers this module writes and reads back. A reader
/// who wants the finding asks for it with [`selected_stream`] instead of parsing the
/// block itself.
#[derive(Clone, Debug, Default)]
struct Captured {
    streams: Vec<CapturedStream>,
    /// How many credential-shaped runs were replaced before anything was written.
    redactions: usize,
}

/// One recorded stream: what was kept of it, and what the kept text is a sample of.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CapturedStream {
    pub name: String,
    pub body: String,
    pub captured_chars: usize,
    pub total_chars: usize,
    pub truncated: bool,
    /// Whether `body` is a failure-first window rather than a plain head — the body was
    /// chosen by what its lines say because it did not fit in [`CAPTURE_CHARS`].
    pub failure_focused: bool,
}

impl CapturedStream {
    /// The marker a reader (and the model) sees: how much was kept, and how.
    pub fn describe(&self) -> String {
        if !self.truncated {
            return format!("{} characters", self.captured_chars);
        }
        if self.failure_focused {
            format!(
                "{} of {} characters, failing lines kept",
                self.captured_chars, self.total_chars
            )
        } else {
            format!(
                "head {} of {} characters",
                self.captured_chars, self.total_chars
            )
        }
    }
}

impl Captured {
    /// Bounds and redacts both streams of a finished run.
    ///
    /// The whole stream is redacted *before* it is bounded, so a credential that the
    /// bound cuts in half cannot survive as a fragment: the prefix rule always matches
    /// from the start of the token, and the token is gone before anything is measured.
    /// Nothing is read from the environment here — the redactor is given the shapes only
    /// — and no command is run: this is the text the child process already produced.
    ///
    /// What survives the bound is chosen by what the lines say, not by where they sit:
    /// the failing lines and their context first, then the head filling what they leave
    /// (see [`crate::failure_focused_window`]). A passing block longer than the capture
    /// used to push the failing documents out of the record entirely.
    fn of(stdout: &[u8], stderr: &[u8]) -> Captured {
        let mut captured = Captured::default();
        for (name, bytes) in [("stdout", stdout), ("stderr", stderr)] {
            let text = String::from_utf8_lossy(bytes).into_owned();
            let redacted = pet_kernel::redact_secrets(&text, "");
            captured.redactions += pet_kernel::redaction_count(&redacted);
            let total_chars = redacted.chars().count();
            let window = crate::failure_focused_window(&redacted, CAPTURE_CHARS);
            captured.streams.push(CapturedStream {
                name: name.to_string(),
                captured_chars: window.text.chars().count(),
                total_chars,
                truncated: total_chars > CAPTURE_CHARS,
                failure_focused: window.failure_focused,
                body: window.text,
            });
        }
        captured
    }

    /// The markers and bodies, for the end of a command summary.
    ///
    /// One format for both streams, including an empty one: `--- stdout (0 characters)
    /// ---` says the command printed nothing, which is different from "nobody recorded
    /// what it printed".
    fn block(&self) -> String {
        let mut out = String::new();
        for stream in &self.streams {
            out.push_str(&format!(
                "\n--- {} ({}) ---\n",
                stream.name,
                stream.describe()
            ));
            if !stream.body.is_empty() {
                out.push_str(&stream.body);
                if !stream.body.ends_with('\n') {
                    out.push('\n');
                }
            }
            out.push_str(&format!("--- end {} ---", stream.name));
        }
        out
    }
}

/// The text inside a `--- … ---` marker line, when the line is one this module wrote.
fn marker_body(line: &str) -> Option<&str> {
    line.trim().strip_prefix("--- ")?.strip_suffix(" ---")
}

/// The streams a recorded command summary carries, in the order they were written.
///
/// Anything that does not look like a block this module wrote yields no streams, so a
/// summary from another producer degrades to "no capture" rather than to a guess.
pub fn recorded_streams(summary: &str) -> Vec<CapturedStream> {
    let mut streams: Vec<CapturedStream> = Vec::new();
    // An open stream and the body lines collected for it so far.
    let mut open: Option<(CapturedStream, String)> = None;
    for line in summary.lines() {
        let Some(inside) = marker_body(line) else {
            if let Some((_, body)) = open.as_mut() {
                body.push_str(line);
                body.push('\n');
            }
            continue;
        };
        if let Some(name) = inside.strip_prefix("end ") {
            if let Some((mut stream, body)) = open.take() {
                if stream.name == name.trim() {
                    stream.body = body.trim_end_matches('\n').to_string();
                    stream.captured_chars = stream.body.chars().count();
                    streams.push(stream);
                }
            }
            continue;
        }
        // A new stream starts here; one that was never closed is dropped rather than
        // guessed at.
        open = None;
        let name = inside.split([' ', ':']).next().unwrap_or_default();
        if name != "stdout" && name != "stderr" {
            continue;
        }
        let (captured_chars, total_chars) = parse_head(inside);
        open = Some((
            CapturedStream {
                name: name.to_string(),
                body: String::new(),
                captured_chars,
                total_chars,
                // Read back from what was written rather than assumed: a stream is
                // truncated exactly when the marker says more text existed than it kept.
                truncated: total_chars > captured_chars,
                failure_focused: inside.contains("failing lines kept"),
            },
            String::new(),
        ));
    }
    streams
}

/// `head 1200 of 3950 characters` / `12 characters` → (captured, total).
fn parse_head(marker: &str) -> (usize, usize) {
    let inside = marker
        .split_once('(')
        .and_then(|(_, rest)| rest.split_once(')'))
        .map(|(inside, _)| inside)
        .unwrap_or_default();
    let numbers: Vec<usize> = inside
        .split_whitespace()
        .filter_map(|word| word.parse::<usize>().ok())
        .collect();
    match numbers.as_slice() {
        [total] => (*total, *total),
        [head, total] => (*head, *total),
        _ => (0, 0),
    }
}

/// The stream a finding should quote: stdout when the command wrote anything to it,
/// stderr only when it did not.
///
/// This is the rule that keeps a model's feedback about the check rather than about the
/// harness: a command's failure explanation lands on stdout for most toolchains, and a
/// command that wrote nothing there has only its diagnostics left to offer.
pub fn selected_stream(summary: &str) -> Option<CapturedStream> {
    let streams = recorded_streams(summary);
    streams
        .iter()
        .find(|stream| stream.name == "stdout" && stream.total_chars > 0)
        .or_else(|| {
            streams
                .iter()
                .find(|stream| stream.name == "stderr" && stream.total_chars > 0)
        })
        .cloned()
}

/// One stream while it is being read: what has been kept of it, what the child actually
/// wrote, and whether the reader has reached the end of the pipe.
struct StreamSink {
    head: Vec<u8>,
    seen: usize,
    dropped: usize,
    finished: bool,
}

impl StreamSink {
    fn new() -> StreamSink {
        StreamSink {
            head: Vec::new(),
            seen: 0,
            dropped: 0,
            finished: false,
        }
    }
}

/// A sink's guard. A reader thread that panicked must not take the record with it:
/// whatever it had already stored is still what the command said.
fn lock(sink: &Mutex<StreamSink>) -> std::sync::MutexGuard<'_, StreamSink> {
    sink.lock().unwrap_or_else(|poison| poison.into_inner())
}

/// 一次问询能得到的三回答：这条管道此刻能不能读。
#[derive(Clone, Copy, PartialEq, Eq)]
enum PipeStatus {
    /// 有字节在等，`read` 会立刻把它们交给读者。
    Readable,
    /// 管道还开着，但此刻没有东西可读。
    Idle,
    /// 不会再有字节了：写端已经全部关闭（EOF），或者管道已断。
    Ended,
}

/// 先问一句，再读。
///
/// 阻塞的 `read` 是这个进程唯一收不回来的动作：验证命令派生的后代只要还握着写端，管道就
/// 永远走不到尽头，停在那一读上的线程也就活过了回合——每超时一次留下两条，在用户的机器
/// 上累积。所以读之前先问管道有没有东西可读：问询本身不阻塞，等待因此可以被打断，读者也
/// 就有了确定的收口路径（见 [`StreamReader::close`]）。
trait PipeWait {
    fn pipe_status(&self) -> PipeStatus;
}

#[cfg(windows)]
mod pipe_probe {
    use super::{PipeStatus, PipeWait};
    use std::os::windows::io::{AsRawHandle, RawHandle};
    use std::process::{ChildStderr, ChildStdout};

    #[link(name = "kernel32")]
    extern "system" {
        fn PeekNamedPipe(
            pipe: RawHandle,
            buffer: *mut std::ffi::c_void,
            buffer_size: u32,
            bytes_read: *mut u32,
            total_available: *mut u32,
            left_this_message: *mut u32,
        ) -> i32;
    }

    /// 管道里现在有多少字节能立刻读走。
    pub(super) fn status(handle: RawHandle) -> PipeStatus {
        let mut available = 0u32;
        // SAFETY: 句柄属于调用者正在读的那条管道，调用期间由它持有、不会关闭；
        // 这里只问数量，不读数据，所以空缓冲区。
        let asked = unsafe {
            PeekNamedPipe(
                handle,
                std::ptr::null_mut(),
                0,
                std::ptr::null_mut(),
                &mut available,
                std::ptr::null_mut(),
            )
        };
        // 问不出来只有一种对读者有意义的解释：这条管道已经不可读了（写端全关，或句柄
        // 失效）。紧跟其后的 `read` 会给出同样的结论，所以这里直接当作尽头。
        if asked == 0 {
            return PipeStatus::Ended;
        }
        if available > 0 {
            PipeStatus::Readable
        } else {
            PipeStatus::Idle
        }
    }

    impl PipeWait for ChildStdout {
        fn pipe_status(&self) -> PipeStatus {
            status(self.as_raw_handle())
        }
    }

    impl PipeWait for ChildStderr {
        fn pipe_status(&self) -> PipeStatus {
            status(self.as_raw_handle())
        }
    }
}

#[cfg(unix)]
mod pipe_probe {
    use super::{PipeStatus, PipeWait};
    use std::os::fd::{AsRawFd, RawFd};
    use std::process::{ChildStderr, ChildStdout};

    #[repr(C)]
    struct PollFd {
        fd: RawFd,
        events: std::os::raw::c_short,
        revents: std::os::raw::c_short,
    }

    /// `nfds_t` 在不同系统上不是同一个类型：Linux 用 `unsigned long`，BSD/macOS 用
    /// `unsigned int`。说错一个字就是把指针读坏，所以按目标分开声明。
    #[cfg(any(target_os = "linux", target_os = "android"))]
    type NFds = std::os::raw::c_ulong;
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    type NFds = std::os::raw::c_uint;

    extern "C" {
        fn poll(fds: *mut PollFd, nfds: NFds, timeout: i32) -> i32;
    }

    /// 这条管道此刻能不能读。超时为 0，所以它不阻塞。
    pub(super) fn status(fd: RawFd) -> PipeStatus {
        const POLLIN: std::os::raw::c_short = 0x001;
        let mut entry = PollFd {
            fd,
            events: POLLIN,
            revents: 0,
        };
        // SAFETY: 一个已初始化的数组项，长度就是 1，超时为 0 使调用立刻返回。
        let ready = unsafe { poll(&mut entry, 1, 0) };
        if ready == 0 {
            return PipeStatus::Idle;
        }
        // 可读、挂断、出错、句柄无效都归到这里：紧跟着的 `read` 会给出 EOF 或错误，
        // 与不先问这一句时的处理完全一致。负数（EINTR 之类）同样交给那次 `read` 定论。
        PipeStatus::Readable
    }

    impl PipeWait for ChildStdout {
        fn pipe_status(&self) -> PipeStatus {
            status(self.as_raw_fd())
        }
    }

    impl PipeWait for ChildStderr {
        fn pipe_status(&self) -> PipeStatus {
            status(self.as_raw_fd())
        }
    }
}

/// 一个还在读管道的线程，以及把它收口的唯一入口。
struct StreamReader {
    stop: Arc<AtomicBool>,
    handle: std::thread::JoinHandle<()>,
}

impl StreamReader {
    /// 让读者停下，并在有界的时间内等它把读端一起带走。
    ///
    /// `true` 表示线程已经结束：管道随之关闭，本次运行没有留下任何还在的线程。
    /// `false` 表示宽限期用完它仍在读——这个结论会被如实写进本次运行，而不是悄悄返回。
    fn close(self, grace: Duration) -> bool {
        self.stop.store(true, Ordering::Release);
        let deadline = Instant::now() + grace;
        while !self.handle.is_finished() {
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
        // 已经结束，`join` 立刻返回；线程持有的管道到这里为止。
        let _ = self.handle.join();
        true
    }
}

/// Reads a pipe to its end in fixed chunks, keeping only what the ceilings allow and
/// draining the rest, so a flooding child never blocks on a full pipe and never grows
/// this process's memory past [`CAPTURE_BYTES_TOTAL`].
///
/// 读者是可以被停掉的：它先问管道有没有东西可读，没有就睡 [`PIPE_WAIT_MS`] 再看一眼，
/// 并且每一轮都看一眼停止旗标。于是"在等一条永远不会到来的尽头"不再是一个没有下场的
/// 状态——[`run_bounded`] 在返回前一定调 [`StreamReader::close`]。
fn spawn_reader<P: PipeWait + Read + Send + 'static>(
    reader: Option<P>,
    sink: Arc<Mutex<StreamSink>>,
    budget: Arc<AtomicUsize>,
) -> StreamReader {
    let stop = Arc::new(AtomicBool::new(false));
    let guarded_stop = Arc::clone(&stop);
    let guarded_sink = Arc::clone(&sink);
    let handle = std::thread::spawn(move || {
        let Some(mut reader) = reader else {
            // 没有管道可读（调用方没有给它一条），与读到尽头一样算这条流读完了。
            lock(&guarded_sink).finished = true;
            return;
        };
        let mut chunk = [0u8; READ_CHUNK_BYTES];
        loop {
            if guarded_stop.load(Ordering::Acquire) {
                // 被停掉：这条流没有读到尽头，`finished` 保持 false 才是实话。
                return;
            }
            match reader.pipe_status() {
                PipeStatus::Ended => break,
                PipeStatus::Idle => {
                    std::thread::sleep(Duration::from_millis(PIPE_WAIT_MS));
                    continue;
                }
                PipeStatus::Readable => {}
            }
            match reader.read(&mut chunk) {
                Ok(0) => break,
                Ok(read) => keep(&guarded_sink, &budget, &chunk[..read]),
                Err(ref error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        lock(&guarded_sink).finished = true;
    });
    StreamReader { stop, handle }
}

/// Keeps what fits under both ceilings and counts the rest as dropped.
fn keep(sink: &Mutex<StreamSink>, budget: &AtomicUsize, chunk: &[u8]) {
    let mut sink = lock(sink);
    sink.seen += chunk.len();
    let room = CAPTURE_BYTES_PER_STREAM.saturating_sub(sink.head.len());
    let granted = reserve(budget, chunk.len().min(room));
    sink.head.extend_from_slice(&chunk[..granted]);
    sink.dropped += chunk.len() - granted;
}

/// Takes up to `want` bytes of the aggregate budget, whatever is left of it.
fn reserve(budget: &AtomicUsize, want: usize) -> usize {
    let mut available = budget.load(Ordering::Acquire);
    loop {
        let granted = want.min(available);
        match budget.compare_exchange_weak(
            available,
            available - granted,
            Ordering::AcqRel,
            Ordering::Acquire,
        ) {
            Ok(_) => return granted,
            Err(actual) => available = actual,
        }
    }
}

/// The command a check runs as: the same working directory, the same pipes, and an
/// environment with the credential-shaped variables removed.
///
/// The environment is built explicitly instead of inherited-with-removals because
/// Windows compares variable names case-insensitively, and a removal is only
/// trustworthy when this code did the comparison itself. Everything not denied — `PATH`,
/// the workspace's own variables, the system's — is passed through unchanged, so the
/// check runs exactly as it did before.
fn verification_command(program: &Path, args: &[String], cwd: &Path) -> Command {
    let mut command = Command::new(program);
    command
        .args(args)
        .current_dir(cwd)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null());
    command.env_clear();
    for (name, value) in std::env::vars_os() {
        let name_text = name.to_string_lossy();
        if name_text.is_empty() || name_text.contains('=') || is_denied_env(&name_text) {
            continue;
        }
        command.env(name, value);
    }
    command
}

fn run_bounded(
    program: &Path,
    args: &[String],
    cwd: &Path,
    timeout_ms: u64,
) -> Result<BoundedRun, String> {
    let mut child = verification_command(program, args, cwd)
        .spawn()
        .map_err(|error| error.to_string())?;
    let budget = Arc::new(AtomicUsize::new(CAPTURE_BYTES_TOTAL));
    let stdout_sink = Arc::new(Mutex::new(StreamSink::new()));
    let stderr_sink = Arc::new(Mutex::new(StreamSink::new()));
    let stdout_reader = spawn_reader(
        child.stdout.take(),
        Arc::clone(&stdout_sink),
        Arc::clone(&budget),
    );
    let stderr_reader = spawn_reader(
        child.stderr.take(),
        Arc::clone(&stderr_sink),
        Arc::clone(&budget),
    );

    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {}
            Err(error) => {
                return Err(format!(
                    "the verification command could not be waited on: {error}"
                ))
            }
        }
        if Instant::now() >= deadline {
            timed_out = true;
            break None;
        }
        std::thread::sleep(Duration::from_millis(10));
    };
    let mut tree_termination = TreeTermination::NotNeeded;
    if timed_out {
        tree_termination = terminate_tree(&mut child);
        // Reap, so a killed child does not linger as a zombie on platforms that
        // care about that.
        let _ = child.wait();
    }

    // The child is gone; its pipes get the same bounded wait they always had. A
    // grandchild that survived on a platform without tree termination can hold them
    // open forever, and the record then says the capture is partial instead of hanging.
    let drain_deadline = Instant::now() + Duration::from_millis(OUTPUT_DRAIN_MS);
    loop {
        let finished = lock(&stdout_sink).finished && lock(&stderr_sink).finished;
        if finished || Instant::now() >= drain_deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    // 等待到期之后读者不许再留在进程里：先关停，再有界地等它把读端一起带走。以前这一步
    // 不存在——写端还在幸存者手里时，两条线程就一直停在 `read` 上，回合早已返回，它们
    // 却活到这个进程结束；每超时一次（或每有一个把 stdout 留给后台进程的检查）就多两条。
    let readers_alive = u32::from(!stdout_reader.close(Duration::from_millis(READER_STOP_MS)))
        + u32::from(!stderr_reader.close(Duration::from_millis(READER_STOP_MS)));
    let (stdout, stdout_total_bytes, stdout_dropped, stdout_finished) = take(&stdout_sink);
    let (stderr, stderr_total_bytes, stderr_dropped, stderr_finished) = take(&stderr_sink);

    Ok(BoundedRun {
        exit_code: status.and_then(|status| status.code()).map(i64::from),
        stdout,
        stderr,
        stdout_total_bytes,
        stderr_total_bytes,
        stdout_dropped,
        stderr_dropped,
        timed_out,
        tree_termination,
        output_complete: stdout_finished && stderr_finished,
        readers_alive,
    })
}

/// What a finished sink holds: the kept bytes, what the child wrote, what was dropped,
/// and whether the reader reached the end of the pipe.
fn take(sink: &Mutex<StreamSink>) -> (Vec<u8>, usize, usize, bool) {
    let mut sink = lock(sink);
    (
        std::mem::take(&mut sink.head),
        sink.seen,
        sink.dropped,
        sink.finished,
    )
}

/// What a command's two streams came to, for a caller that needs a verdict and the head of the
/// text rather than a verification record.
pub(crate) struct BoundedText {
    pub exit_code: Option<i64>,
    pub stdout: String,
    pub stderr: String,
    /// `false` when either stream was cut off by the capture ceilings, or a reader did not reach
    /// the end of its pipe: the text is a head of the stream, not the stream.
    pub complete: bool,
    pub timed_out: bool,
}

/// Runs one command under the verifier's own bounds and hands back its streams as text.
///
/// The environment probe (P2-3, [`crate::environment`]) is the caller: it asks git two questions
/// per request and must not be able to hang, flood this process's memory, or leave a child or a
/// reader thread behind when it does. Reusing this runner rather than writing a second one is the
/// point — a probe bounded differently from a hanging check is a second bound nobody measured.
///
/// The child inherits the same filtered environment a check does, so a git that reads a token out
/// of the environment cannot put it into a prompt through this path either.
pub(crate) fn run_text(
    program: &str,
    args: &[&str],
    cwd: &Path,
    timeout_ms: u64,
) -> Result<BoundedText, String> {
    let argv: Vec<String> = args.iter().map(|arg| (*arg).to_string()).collect();
    let run = run_bounded(Path::new(program), &argv, cwd, timeout_ms.max(1))?;
    Ok(BoundedText {
        exit_code: run.exit_code,
        stdout: String::from_utf8_lossy(&run.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&run.stderr).into_owned(),
        complete: run.output_complete && run.stdout_dropped == 0 && run.stderr_dropped == 0,
        timed_out: run.timed_out,
    })
}

/// Kills the child and everything it started.
///
/// On Windows `taskkill /T` walks the tree; elsewhere there is no portable way to
/// create a process group with the standard library, so only the direct child can
/// be killed and the caller records that the platform lacks the capability.
fn terminate_tree(child: &mut std::process::Child) -> TreeTermination {
    #[cfg(windows)]
    {
        let pid = child.id().to_string();
        let killed = Command::new("taskkill")
            .args(["/PID", &pid, "/T", "/F"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|status| status.success())
            .unwrap_or(false);
        if killed {
            return TreeTermination::TreeKilled;
        }
        if child.kill().is_ok() {
            TreeTermination::ChildOnly
        } else {
            TreeTermination::Failed
        }
    }
    #[cfg(not(windows))]
    {
        if child.kill().is_ok() {
            TreeTermination::ChildOnly
        } else {
            TreeTermination::Failed
        }
    }
}

fn run_verification(
    ctx: VerifyContext,
    timeout_ms: u64,
    max_output_bytes: u64,
) -> Result<VerificationOutcome, String> {
    let spec: VerifySpec = ctx.spec.clone();
    if spec.command.is_empty() {
        return Ok(inconclusive(
            &ctx,
            "no_machine_check_available",
            "the verification spec has an empty command",
        ));
    }
    let program = pet_kernel::paths::native_path(&spec.command[0]);
    let started_at = now_rfc3339_millis();
    let run = match run_bounded(
        Path::new(&program),
        &spec.command[1..],
        &spec.cwd,
        timeout_ms,
    ) {
        Ok(run) => run,
        Err(error) => {
            return Ok(inconclusive(
                &ctx,
                "environment_not_reproducible",
                &format!("the verification command could not run: {error}"),
            ))
        }
    };
    let captured_at = now_rfc3339_millis();
    let BoundedRun {
        exit_code,
        stdout,
        stderr,
        stdout_total_bytes,
        stderr_total_bytes,
        stdout_dropped,
        stderr_dropped,
        timed_out,
        tree_termination,
        output_complete,
        readers_alive,
    } = run;
    let mut evidence = Vec::new();
    // Output past the capture ceiling is not a pass, whatever the exit status says: the
    // command printed more than this record can carry, so nothing downstream — the
    // record, the finding, the model — can inspect what it actually checked.
    let output_over_limit = stdout_dropped > 0
        || stderr_dropped > 0
        || (stdout_total_bytes as u64).saturating_add(stderr_total_bytes as u64) > max_output_bytes;
    let exit_ok =
        !timed_out && !output_over_limit && exit_code == Some(i64::from(spec.expect_exit_code));
    let capture_note = if output_over_limit {
        format!(
            "its output exceeded the {CAPTURE_BYTES_PER_STREAM}-byte capture limit per stream \
             (stdout {stdout_total_bytes} byte(s), stderr {stderr_total_bytes} byte(s), \
             {} byte(s) discarded), so this run is not evidence of a pass",
            stdout_dropped + stderr_dropped
        )
    } else {
        String::new()
    };
    let execution_note = if timed_out {
        format!(
            "the command exceeded its {timeout_ms}ms deadline and was stopped (process tree: {}{})",
            tree_termination.as_str(),
            if output_complete {
                ""
            } else {
                ", output capture incomplete"
            }
        )
    } else if output_over_limit {
        format!("the command finished within its {timeout_ms}ms deadline, but {capture_note}")
    } else {
        format!(
            "the command finished within its {timeout_ms}ms deadline; output capture {}",
            if output_complete {
                "complete"
            } else {
                "incomplete"
            }
        )
    };
    // 读者线程停不下来时，记录说的是"还在跑"。这条路径本不该发生——返回前读者一定被关
    // 停——但一旦发生，它必须是一条写下来的事实，而不是一个安静的返回。
    let execution_note = if readers_alive > 0 {
        format!("{execution_note}, {readers_alive} pipe reader(s) still running")
    } else {
        execution_note
    };
    // What the command said, bounded and redacted, is part of the record. Without it
    // the finding read "exit 1, 3950 byte(s) of stdout" and the one actor that could
    // fix the work — the model — was told a size instead of a message.
    let captured = Captured::of(&stdout, &stderr);
    let redaction_note = match captured.redactions {
        0 => String::new(),
        1 => "; 1 credential-shaped string redacted".to_string(),
        count => format!("; {count} credential-shaped strings redacted"),
    };
    let command_summary = format!(
        "exit {exit_code:?}, {stdout_total_bytes} byte(s) of stdout, {stderr_total_bytes} \
         byte(s) of stderr; {execution_note}{redaction_note}{}",
        captured.block()
    );

    evidence.push(json!({
        "evidenceId": format!("evidence:{}-command", ctx.verification_id_suffix()),
        "kind": "command_output",
        "independence": "separate_process",
        "capturedAt": captured_at,
        "reference": {
            "refType": "command",
            "command": {"argv": spec.command, "cwd": spec.cwd.display().to_string(), "shell": "argv"}
        },
        "digest": sha256_digest(&stdout),
        "exitCode": exit_code,
        "confirms": if exit_ok { "pass" } else { "fail" },
        "summary": command_summary,
    }));
    evidence.push(json!({
        "evidenceId": format!("evidence:{}-exit", ctx.verification_id_suffix()),
        "kind": "exit_code",
        "independence": "separate_process",
        "capturedAt": captured_at,
        "reference": {
            "refType": "command",
            "command": {"argv": spec.command, "cwd": spec.cwd.display().to_string(), "shell": "argv"}
        },
        "digest": sha256_digest(format!("{exit_code:?}").as_bytes()),
        "exitCode": exit_code,
        "confirms": if exit_ok { "pass" } else { "fail" },
        "summary": execution_note,
    }));

    let mut artifact_ok = true;
    let mut artifact_note = String::new();
    if let (Some(path), Some(expected)) = (&spec.expect_file, &spec.expect_digest) {
        match std::fs::read(path) {
            Ok(bytes) => {
                let digest = sha256_digest(&bytes);
                artifact_ok = &digest == expected;
                artifact_note = format!("{} is {digest}", path.display());
                evidence.push(json!({
                    "evidenceId": format!("evidence:{}-file", ctx.verification_id_suffix()),
                    "kind": "file_digest",
                    "independence": "separate_process",
                    "capturedAt": captured_at,
                    "reference": {"refType": "path", "path": path.display().to_string()},
                    "digest": digest,
                    "confirms": if artifact_ok { "match" } else { "mismatch" },
                    "summary": format!("expected {expected}"),
                }));
            }
            Err(error) => {
                artifact_ok = false;
                artifact_note = format!("{} could not be read: {error}", path.display());
                evidence.push(json!({
                    "evidenceId": format!("evidence:{}-file", ctx.verification_id_suffix()),
                    "kind": "file_state",
                    "independence": "separate_process",
                    "capturedAt": captured_at,
                    "reference": {"refType": "path", "path": path.display().to_string()},
                    "digest": sha256_digest(artifact_note.as_bytes()),
                    "confirms": "absent",
                    "summary": artifact_note,
                }));
            }
        }
    }

    // A run that was stopped at its deadline, that printed more than the capture
    // accepts, or that never produced an exit status (it was killed, and not by this
    // verifier's own deadline) judged nothing. None of those is a statement about the
    // work: they are the absence of one, and the terminal has a separate code for it
    // (`verification_inconclusive`, D4.5-A8). What is left is the ordinary split — the
    // criterion's own answer (`Failed`) or a pass (`Verified`).
    let verifier_failed = timed_out || output_over_limit || exit_code.is_none();
    let verdict = if verifier_failed {
        Verdict::Inconclusive
    } else if !(exit_ok && artifact_ok) {
        Verdict::Failed
    } else {
        Verdict::Verified
    };
    let mut reason_codes = Vec::new();
    if timed_out {
        reason_codes.push(json!({
            "code": "verifier_timeout",
            "detail": format!(
                "the verification command did not finish within {timeout_ms}ms; it was \
                 terminated ({}) and the run is not evidence of anything",
                tree_termination.as_str()
            ),
        }));
    }
    if output_over_limit {
        reason_codes.push(json!({
            "code": "verifier_output_limit",
            "detail": format!(
                "the verification command printed more than the capture accepts \
                 ({CAPTURE_BYTES_PER_STREAM} byte(s) per stream, {CAPTURE_BYTES_TOTAL} \
                 byte(s) in total): stdout {stdout_total_bytes} byte(s), stderr \
                 {stderr_total_bytes} byte(s). The excess was drained and discarded, so \
                 the run cannot be inspected and cannot be a pass"
            ),
        }));
    }
    if exit_code.is_none() && !timed_out {
        reason_codes.push(json!({
            "code": "verifier_failed",
            "detail": format!(
                "the verification command ended without an exit status — it was \
                 terminated by a signal, or could not be waited for ({}) — so it never \
                 answered the question it was run to answer",
                tree_termination.as_str()
            ),
        }));
    }
    let reason_codes = json!(reason_codes);
    let notes = if artifact_note.is_empty() {
        execution_note.clone()
    } else {
        format!("{artifact_note}; {execution_note}")
    };
    let result = json!({
        "verificationId": ctx.verification_id,
        "schemaVersion": "g1-verification-v1",
        "target": {
            "profileId": ctx.target.profile_id,
            "backendId": ctx.target.backend_id,
            "sessionId": ctx.target.session_id,
            "branchId": ctx.target.branch_id,
            "turnId": ctx.target_turn_id(),
        },
        "claim": {
            "claimId": format!("claim:{}", ctx.verification_id_suffix()),
            "claimKind": "task_completion",
            "claimedBy": "model",
            "claimedAt": started_at,
            "claimSummary": "the tool writes reported by this turn satisfy the verification command",
        },
        "verifier": {
            "kind": "process_probe",
            "verifierId": VERIFIER_ID,
            "independence": "separate_process",
            "implementationVersion": VERIFIER_VERSION,
            "ranAt": captured_at,
            "actorRef": ctx.target_turn_id(),
        },
        "evidence": evidence,
        "environment": {
            "environmentRef": format!("env:{}", std::env::consts::OS),
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "runtimeVersion": env!("CARGO_PKG_VERSION"),
            "workingDir": spec.cwd.display().to_string(),
            "capturedAt": captured_at,
        },
        "verdict": verdict,
        // Only a run that stayed inside its deadline can be evidence of anything;
        // a stopped run reports why in `reasonCodes` and `notes`.
        "reasonCodes": reason_codes,
        "selfReportUsedAsEvidence": false,
        "verifiedAt": captured_at,
        "notes": notes,
    });
    let canonical = canonicalize(&result).map_err(|error| error.to_string())?;
    let digest = sha256_digest(canonical.as_bytes());
    if !is_digest(&digest) {
        return Err("verification digest is malformed".to_string());
    }
    Ok(VerificationOutcome {
        verdict,
        independence: VerifierIndependence::SeparateProcess,
        result,
        result_digest: digest,
    })
}

fn inconclusive(ctx: &VerifyContext, code: &str, detail: &str) -> VerificationOutcome {
    let result = json!({
        "verificationId": ctx.verification_id,
        "schemaVersion": "g1-verification-v1",
        "target": {
            "profileId": ctx.target.profile_id,
            "backendId": ctx.target.backend_id,
            "sessionId": ctx.target.session_id,
            "branchId": ctx.target.branch_id,
            "turnId": ctx.target_turn_id(),
        },
        "claim": {
            "claimId": format!("claim:{}", ctx.verification_id_suffix()),
            "claimKind": "task_completion",
            "claimedBy": "model",
            "claimedAt": now_rfc3339_millis(),
        },
        "verifier": {
            "kind": "process_probe",
            "verifierId": VERIFIER_ID,
            "independence": "separate_process",
            "implementationVersion": VERIFIER_VERSION,
            "ranAt": now_rfc3339_millis(),
            "actorRef": ctx.target_turn_id(),
        },
        "evidence": [{
            "evidenceId": format!("evidence:{}-missing", ctx.verification_id_suffix()),
            "kind": "environment_snapshot",
            "independence": "separate_process",
            "capturedAt": now_rfc3339_millis(),
            "reference": {"refType": "attestation", "attestation": detail},
            "digest": sha256_digest(detail.as_bytes()),
            "confirms": "absent",
            "summary": detail,
        }],
        "environment": {
            "environmentRef": format!("env:{}", std::env::consts::OS),
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "runtimeVersion": env!("CARGO_PKG_VERSION"),
            "workingDir": ctx.spec.cwd.display().to_string(),
            "capturedAt": now_rfc3339_millis(),
        },
        "verdict": "inconclusive",
        "reasonCodes": [{"code": code, "detail": detail}],
        "selfReportUsedAsEvidence": false,
        "verifiedAt": now_rfc3339_millis(),
    });
    let digest = canonicalize(&result)
        .map(|text| sha256_digest(text.as_bytes()))
        .unwrap_or_else(|_| sha256_digest(b"unavailable"));
    VerificationOutcome {
        verdict: Verdict::Inconclusive,
        independence: VerifierIndependence::SeparateProcess,
        result,
        result_digest: digest,
    }
}

// ---------------------------------------------------------------------------
// The artifacts verifier
// ---------------------------------------------------------------------------

/// The verifier behind `verifySpec {mode: "artifacts"}`.
///
/// Command mode asks the submission's own program whether the claim holds. Artifacts
/// mode has no such program: a model that could name the program could name one that
/// exits 0, and the whole verification would be the model agreeing with itself. So the
/// expectation comes from the turn instead — the paths its successful writes left and
/// the digest read back right after each write (see `TurnSession::record_turn_artifact`)
/// — and this verifier hands that expectation to a child process, which recomputes every
/// digest from its own read.
///
/// The child is `pet-harness verify-artifacts`, spawned from this very executable
/// ([`ArtifactVerifier::new`] resolves `std::env::current_exe()`): a shipped harness is
/// checked by the code it was built from, with no second install path and no version
/// skew. That child is store-free by construction, so it runs while the harness still
/// holds the store's single-writer lease. It inherits the same scrubbed environment as
/// every other verification child ([`verification_command`]), so a key in this process
/// cannot reach it.
#[derive(Clone, Debug)]
pub struct ArtifactVerifier {
    exe: PathBuf,
    timeout_ms: u64,
}

pub const ARTIFACT_VERIFIER_ID: &str = "pet-harness/artifact-verifier";
/// Bumped whenever what an artifacts pass means changes.
pub const ARTIFACT_VERIFIER_VERSION: &str = "1";
/// The subcommand of this same binary the verifier spawns.
pub const ARTIFACT_SUBCOMMAND: &str = "verify-artifacts";

impl Default for ArtifactVerifier {
    fn default() -> Self {
        ArtifactVerifier::new()
    }
}

impl ArtifactVerifier {
    /// Checks with this build's own executable.
    ///
    /// A binary that cannot locate itself cannot verify anything, and says so at verify
    /// time (an `Unavailable` verdict) rather than falling back to a `PATH` lookup, which
    /// could run a different harness than the one that made the write.
    pub fn new() -> ArtifactVerifier {
        ArtifactVerifier {
            exe: std::env::current_exe().unwrap_or_default(),
            timeout_ms: configured_timeout_ms(),
        }
    }

    /// A checker binary chosen explicitly. Used by tests, which run inside a test
    /// executable rather than the harness.
    pub fn with_exe(exe: impl Into<PathBuf>) -> ArtifactVerifier {
        ArtifactVerifier {
            exe: exe.into(),
            timeout_ms: configured_timeout_ms(),
        }
    }

    pub fn with_timeout_ms(mut self, timeout_ms: u64) -> ArtifactVerifier {
        self.timeout_ms = timeout_ms.clamp(MIN_VERIFIER_TIMEOUT_MS, MAX_VERIFIER_TIMEOUT_MS);
        self
    }

    pub fn timeout_ms(&self) -> u64 {
        self.timeout_ms
    }

    pub fn exe(&self) -> &Path {
        &self.exe
    }
}

impl Verifier for ArtifactVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        let timeout_ms = self.timeout_ms;
        let exe = self.exe.clone();
        Box::pin(async move { run_artifact_verification(ctx, exe, timeout_ms) })
    }
}

fn run_artifact_verification(
    ctx: VerifyContext,
    exe: PathBuf,
    timeout_ms: u64,
) -> Result<VerificationOutcome, String> {
    let started_at = now_rfc3339_millis();
    if exe.as_os_str().is_empty() {
        return Ok(inconclusive(
            &ctx,
            "environment_not_reproducible",
            "this build cannot locate its own executable, so `verify-artifacts` cannot be \
             spawned; no artifact was read and no verdict exists",
        ));
    }
    let manifest = ArtifactManifest::new(ctx.target_turn_id(), ctx.spec.artifacts.clone());
    let manifest_path = match write_manifest(&ctx, &manifest) {
        Ok(path) => path,
        Err(error) => {
            return Ok(inconclusive(
                &ctx,
                "environment_not_reproducible",
                &format!("the artifact manifest could not be written: {error}"),
            ))
        }
    };
    // The child reads files, not the store: its working directory only has to exist, and
    // the paths in the manifest are absolute, so a workspace that vanished is not a
    // reason to fail here — the per-artifact checks report that.
    let cwd = if ctx.spec.cwd.is_dir() {
        ctx.spec.cwd.clone()
    } else if ctx.workspace_root.is_dir() {
        ctx.workspace_root.clone()
    } else {
        std::env::temp_dir()
    };
    let args: Vec<String> = vec![
        ARTIFACT_SUBCOMMAND.to_string(),
        "--manifest".to_string(),
        manifest_path.display().to_string(),
    ];
    // One argv, recorded and run: a record that names a command this verifier did not
    // actually execute would be evidence about nothing.
    let argv: Vec<String> = std::iter::once(exe.display().to_string())
        .chain(args.iter().cloned())
        .collect();
    let run = run_bounded(&exe, &args, &cwd, timeout_ms);
    // The manifest exists only for the length of the child's life. Everything it said is
    // in the record below (each evidence item carries the expected and observed digest),
    // so nothing is lost by removing it.
    let _ = std::fs::remove_file(&manifest_path);
    let run = match run {
        Ok(run) => run,
        Err(error) => {
            return Ok(inconclusive(
                &ctx,
                "environment_not_reproducible",
                &format!("the artifact checker could not run: {error}"),
            ))
        }
    };
    let captured_at = now_rfc3339_millis();
    let BoundedRun {
        exit_code,
        stdout,
        stderr,
        stdout_total_bytes,
        stderr_total_bytes,
        stdout_dropped,
        stderr_dropped,
        timed_out,
        tree_termination,
        output_complete,
        readers_alive,
    } = run;
    let output_over_limit = stdout_dropped > 0 || stderr_dropped > 0;
    let report: Option<ArtifactReport> = serde_json::from_slice::<ArtifactReport>(&stdout)
        .ok()
        .filter(|report| {
            // A report that does not describe the manifest we sent is not evidence about
            // these artifacts, whatever its verdict says.
            report.version == ARTIFACT_WIRE_VERSION && report.checked == manifest.entries.len()
        });
    let report_ok = report.as_ref().map(|report| report.ok).unwrap_or(false);
    let exit_ok = !timed_out && !output_over_limit && exit_code == Some(0);
    // The same split the command verifier makes (D4.5-A8): a checker that was stopped at
    // its deadline, whose report could not be captured, or that printed no readable
    // report at all did not judge these artifacts. A report that says "these digests do
    // not match" is a judgement and stays `Failed`.
    let checker_judged = report.is_some() && !timed_out && !output_over_limit;
    let verdict = if !checker_judged {
        Verdict::Inconclusive
    } else if exit_ok && report_ok {
        Verdict::Verified
    } else {
        Verdict::Failed
    };

    let mut evidence = Vec::new();
    let scope = report
        .as_ref()
        .map(|report| report.scope.clone())
        .unwrap_or_else(|| ARTIFACT_SCOPE_NOTE.to_string());
    let execution_note = if timed_out {
        format!(
            "the artifact checker exceeded its {timeout_ms}ms deadline and was stopped \
             (process tree: {})",
            tree_termination.as_str()
        )
    } else if output_over_limit {
        format!(
            "the artifact checker printed more than the capture accepts (stdout \
             {stdout_total_bytes} byte(s), stderr {stderr_total_bytes} byte(s)); the excess \
             was discarded, so this run cannot be a pass"
        )
    } else {
        format!(
            "the checker finished within its {timeout_ms}ms deadline; output capture {}",
            if output_complete {
                "complete"
            } else {
                "incomplete"
            }
        )
    };
    // 与命令验证那条路一样：读者停不下来时，记录说的是"还在跑"，不是安静的返回。
    let execution_note = if readers_alive > 0 {
        format!("{execution_note}, {readers_alive} pipe reader(s) still running")
    } else {
        execution_note
    };
    let checker_note = match &report {
        Some(report) => format!(
            "{} artifact(s) checked, {} failed; the checker read the manifest this verifier \
             wrote, whose expected digests are repeated in the artifact evidence below",
            report.checked, report.failures
        ),
        None if timed_out || output_over_limit => execution_note.clone(),
        None => {
            // The checker's own words are the only actionable thing a failed run has, and
            // they are quoted through the same redactor as a command check's: a checker
            // that printed its environment must not put a key into the record.
            let stderr_text = pet_kernel::redact_secrets(&String::from_utf8_lossy(&stderr), "");
            format!(
                "the checker exited {exit_code:?} without a readable report; its own words: {}",
                bounded_text(stderr_text.trim(), 1_000)
            )
        }
    };
    evidence.push(json!({
        "evidenceId": format!("evidence:{}-checker", ctx.verification_id_suffix()),
        "kind": "command_output",
        "independence": "separate_process",
        "capturedAt": captured_at,
        "reference": {
            "refType": "command",
            "command": {"argv": argv, "cwd": cwd.display().to_string(), "shell": "argv"}
        },
        "digest": sha256_digest(&stdout),
        "exitCode": exit_code,
        "confirms": if exit_ok { "pass" } else { "fail" },
        "summary": format!("exit {exit_code:?}; {checker_note}; {scope}"),
    }));

    let mut reason_codes: Vec<Value> = Vec::new();
    match &report {
        Some(report) => {
            if report.checked == 0 {
                reason_codes.push(json!({
                    "code": "no_artifacts_written",
                    "detail": "this turn's successful writes named no file, so artifacts mode \
                               has nothing to check: a turn that produced nothing cannot be \
                               verified by looking at what it produced",
                }));
            }
            for check in &report.checks {
                evidence.push(json!({
                    "evidenceId": format!(
                        "evidence:{}-artifact-{}",
                        ctx.verification_id_suffix(),
                        evidence.len()
                    ),
                    "kind": match check.status {
                        ArtifactStatus::Ok
                        | ArtifactStatus::DigestChanged
                        | ArtifactStatus::DigestUnknown => "file_digest",
                        _ => "file_state",
                    },
                    "independence": "separate_process",
                    "capturedAt": captured_at,
                    "reference": {"refType": "path", "path": check.path},
                    "artifactRef": check.path,
                    "digest": check
                        .observed_digest
                        .clone()
                        .unwrap_or_else(|| sha256_digest(check.detail.as_bytes())),
                    "confirms": match check.status {
                        ArtifactStatus::Ok => "match",
                        ArtifactStatus::Missing => "absent",
                        ArtifactStatus::DigestChanged => "mismatch",
                        _ => "fail",
                    },
                    "summary": format!(
                        "{}: {}",
                        check.kind.describe(),
                        check.detail
                    ),
                }));
                if !check.status.is_pass() {
                    reason_codes.push(json!({
                        "code": check.status.reason_code(),
                        "detail": bounded_text(&check.detail, 1_024),
                    }));
                }
            }
        }
        None => {
            reason_codes.push(json!({
                "code": "artifact_check_unreadable",
                "detail": format!(
                    "the artifact checker exited {exit_code:?} without a report this build \
                     can read ({} byte(s) of stdout captured)",
                    stdout_total_bytes
                ),
            }));
        }
    }
    if timed_out {
        reason_codes.push(json!({
            "code": "verifier_timeout",
            "detail": format!(
                "the artifact checker did not finish within {timeout_ms}ms; it was terminated \
                 ({}) and this run is not evidence of anything",
                tree_termination.as_str()
            ),
        }));
    }
    if output_over_limit {
        reason_codes.push(json!({
            "code": "verifier_output_limit",
            "detail": format!(
                "the artifact checker printed more than the capture accepts (stdout \
                 {stdout_total_bytes} byte(s), stderr {stderr_total_bytes} byte(s)); the \
                 excess was discarded, so this run cannot be inspected and cannot be a pass"
            ),
        }));
    }

    let mut notes = scope.clone();
    if let Some(report) = &report {
        notes.push_str(&format!(
            "; {} artifact(s) checked by {} {}",
            report.checked, ARTIFACT_VERIFIER_ID, report.checker_version
        ));
        for check in &report.checks {
            if !check.status.is_pass() {
                notes.push_str("; ");
                notes.push_str(&check.detail);
            }
        }
    } else {
        notes.push_str("; ");
        notes.push_str(&checker_note);
    }
    let result = json!({
        "verificationId": ctx.verification_id,
        "schemaVersion": "g1-verification-v1",
        "target": {
            "profileId": ctx.target.profile_id,
            "backendId": ctx.target.backend_id,
            "sessionId": ctx.target.session_id,
            "branchId": ctx.target.branch_id,
            "turnId": ctx.target_turn_id(),
        },
        "claim": {
            "claimId": format!("claim:{}", ctx.verification_id_suffix()),
            // Not `task_completion`: what was established is that the artifacts were
            // built and survived, which is a narrower claim than the task being done.
            "claimKind": "artifact_built",
            "claimedBy": "model",
            "claimedAt": started_at,
            "claimSummary": format!(
                "the files this turn wrote are still present, byte-identical to what the \
                 turn left, and structurally readable: {scope}"
            ),
        },
        "verifier": {
            "kind": "process_probe",
            "verifierId": ARTIFACT_VERIFIER_ID,
            "independence": "separate_process",
            "implementationVersion": ARTIFACT_VERIFIER_VERSION,
            "ranAt": captured_at,
            "actorRef": ctx.target_turn_id(),
        },
        "evidence": evidence,
        "environment": {
            "environmentRef": match &report {
                Some(report) => format!("checker:{}@{}", report.checker_version, std::env::consts::OS),
                None => format!("env:{}", std::env::consts::OS),
            },
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "runtimeVersion": match &report {
                Some(report) => report.checker_version.clone(),
                None => env!("CARGO_PKG_VERSION").to_string(),
            },
            "workingDir": cwd.display().to_string(),
            "capturedAt": captured_at,
        },
        "verdict": verdict,
        "reasonCodes": json!(reason_codes),
        "selfReportUsedAsEvidence": false,
        "verifiedAt": captured_at,
        "notes": bounded_text(&notes, 4_096),
    });
    let canonical = canonicalize(&result).map_err(|error| error.to_string())?;
    let digest = sha256_digest(canonical.as_bytes());
    if !is_digest(&digest) {
        return Err("verification digest is malformed".to_string());
    }
    Ok(VerificationOutcome {
        verdict,
        independence: VerifierIndependence::SeparateProcess,
        result,
        result_digest: digest,
    })
}

/// Writes the manifest next to nothing else: a per-attempt file name in the system temp
/// directory, so two turns verifying at once cannot read each other's expectations.
///
/// The name carries a process-wide counter as well as the attempt id, the pid and the
/// clock. Two turns of two sessions in the same process can reach verification in the same
/// millisecond, and an attempt id alone (`verification:t1`) is not unique across them: a
/// shared manifest path meant one turn's checker read another turn's expectations, which
/// is a wrong verdict, not a test problem.
fn write_manifest(ctx: &VerifyContext, manifest: &ArtifactManifest) -> Result<PathBuf, String> {
    static MANIFEST_SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let ordinal = MANIFEST_SEQ.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let name = format!(
        "pet-artifacts-{}-{}-{}-{}.json",
        sanitized(&ctx.verification_id_suffix()),
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        ordinal
    );
    let path = std::env::temp_dir().join(name);
    let bytes = serde_json::to_vec_pretty(manifest).map_err(|error| error.to_string())?;
    std::fs::write(&path, bytes).map_err(|error| format!("{}: {error}", path.display()))?;
    Ok(path)
}

fn sanitized(value: &str) -> String {
    value
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || character == '-' || character == '_' {
                character
            } else {
                '_'
            }
        })
        .collect()
}

/// Cuts text to `limit` characters, marking where it was cut. The verification schema
/// bounds several of these fields, and a cut record is better than a rejected one.
fn bounded_text(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let notice = " […cut]";
    let keep = limit.saturating_sub(notice.chars().count());
    let mut cut: String = text.chars().take(keep).collect();
    cut.push_str(notice);
    cut
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::artifacts::ArtifactEntry;
    use pet_kernel::Identity;
    use std::path::PathBuf;

    fn context(dir: &Path, command: Vec<String>, expect_exit_code: i32) -> VerifyContext {
        VerifyContext {
            turn_id: "turn:t1".to_string(),
            verification_id: "verification:v1".to_string(),
            workspace_root: dir.to_path_buf(),
            spec: VerifySpec {
                mode: pet_kernel::VerifyMode::Command,
                command,
                cwd: dir.to_path_buf(),
                expect_exit_code,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            },
            target: Identity::new(
                "profile:p",
                "instance:i",
                1,
                "backend:b",
                "session:s",
                "branch:br",
            )
            .with_turn("turn:t1"),
        }
    }

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-verify-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    /// A command that sleeps for `seconds` without needing a shell.
    fn sleeper(seconds: u32) -> Vec<String> {
        if cfg!(windows) {
            let mut argv = vec!["ping".to_string(), "-n".to_string()];
            argv.push((seconds + 1).to_string());
            argv.push("127.0.0.1".to_string());
            argv
        } else {
            vec!["sleep".to_string(), seconds.to_string()]
        }
    }

    fn timeout_reason(result: &serde_json::Value) -> String {
        result["reasonCodes"]
            .as_array()
            .and_then(|codes| codes.first())
            .and_then(|code| code["code"].as_str())
            .unwrap_or_default()
            .to_string()
    }

    #[test]
    fn a_command_inside_its_deadline_still_verifies() {
        let dir = temp_dir("ok");
        let argv = if cfg!(windows) {
            vec!["cmd".to_string(), "/c".to_string(), "exit 0".to_string()]
        } else {
            vec!["true".to_string()]
        };
        let ctx = context(&dir, argv, 0);
        let outcome = ProcessVerifier::with_timeout_ms(5_000)
            .verify(ctx)
            .now_or_never_for_test();
        assert_eq!(outcome.verdict, Verdict::Verified, "{}", outcome.result);
        assert_eq!(outcome.result["reasonCodes"], json!([]));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_command_that_overruns_the_deadline_fails_and_says_it_timed_out() {
        let dir = temp_dir("timeout");
        let ctx = context(&dir, sleeper(20), 0);
        let started = Instant::now();
        let outcome = ProcessVerifier::with_timeout_ms(500)
            .verify(ctx)
            .now_or_never_for_test();
        assert!(
            started.elapsed() < Duration::from_secs(10),
            "the verifier must return when its deadline passes"
        );
        assert_eq!(
            outcome.verdict,
            Verdict::Inconclusive,
            "a stopped run judged nothing (D4.5-A8): it is not a pass, and it is not a \
             finding about the work either"
        );
        assert_eq!(timeout_reason(&outcome.result), "verifier_timeout");
        let notes = outcome.result["notes"].as_str().unwrap_or_default();
        assert!(notes.contains("500ms"), "got {notes:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn the_deadline_is_configurable_and_clamped() {
        assert_eq!(ProcessVerifier::new().timeout_ms(), configured_timeout_ms());
        assert_eq!(ProcessVerifier::with_timeout_ms(0).timeout_ms(), 250);
        assert_eq!(
            ProcessVerifier::with_timeout_ms(u64::MAX).timeout_ms(),
            MAX_VERIFIER_TIMEOUT_MS
        );
        assert_eq!(ProcessVerifier::with_timeout_ms(2_000).timeout_ms(), 2_000);
    }

    #[cfg(windows)]
    #[test]
    fn a_timed_out_command_takes_its_children_with_it() {
        let dir = temp_dir("tree");
        let script = dir.join("kill-me.bat");
        // The batch file waits, then leaves a marker. If only `cmd` were killed,
        // `ping` would finish and the marker would appear.
        std::fs::write(
            &script,
            "@echo off\r\nping -n 4 127.0.0.1 >nul\r\necho alive> marker.txt\r\n",
        )
        .expect("script");
        let ctx = context(
            &dir,
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                script.display().to_string(),
            ],
            0,
        );
        let outcome = ProcessVerifier::with_timeout_ms(500)
            .verify(ctx)
            .now_or_never_for_test();
        // What this test is about is the tree, not the verdict: a stopped run is
        // `Inconclusive` since D4.5-A8 (it judged nothing), and the point of the sample
        // is that nothing of the tree outlives the deadline.
        assert_eq!(outcome.verdict, Verdict::Inconclusive);
        assert!(
            outcome.result["evidence"][0]["summary"]
                .as_str()
                .unwrap_or_default()
                .contains("taskkill_tree"),
            "the record must say the tree was terminated: {}",
            outcome.result["evidence"][0]
        );
        // Give the grandchild every chance to write its marker.
        std::thread::sleep(Duration::from_secs(5));
        assert!(
            !dir.join("marker.txt").exists(),
            "the grandchild survived the deadline"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A command that starts a process holding its stdout and exits at once, plus the argv
    /// that runs it. The grandchild inherits the pipe and keeps it open after this run's
    /// own tree is gone, so nothing this run does will ever reach the end of that stream.
    fn pipe_holder(dir: &Path) -> Vec<String> {
        if cfg!(windows) {
            let path = dir.join("hold-pipe.bat");
            std::fs::write(&path, "@echo off\r\nstart /b ping -n 4 127.0.0.1\r\n").expect("script");
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                path.display().to_string(),
            ]
        } else {
            // `&` puts the sleep in the background with the inherited pipe; the shell
            // exits immediately and leaves it holding the write end.
            vec!["sh".to_string(), "-c".to_string(), "sleep 4 &".to_string()]
        }
    }

    /// 一条被后代握着的管道不会走到尽头：读者以前就停在那里，回合结束了线程还在，每来一
    /// 次就多两条。运行返回之前读者必须已经有确定的收口，所以断言它们全都不在了。
    #[test]
    fn a_run_closes_its_readers_before_it_returns() {
        let dir = temp_dir("readers");
        let argv = pipe_holder(&dir);
        let run = run_bounded(Path::new(&argv[0]), &argv[1..], &dir, 30_000).expect("a run");
        assert_eq!(run.exit_code, Some(0), "the command itself finished");
        assert_eq!(
            run.readers_alive, 0,
            "a reader outlived the run: the pipe is still held by something else"
        );
        assert!(
            !run.output_complete,
            "a pipe held by a descendant never reaches its end, so the capture is partial \
             — and saying otherwise would be the lie this test exists to prevent"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The verifier is async but synchronous inside; this keeps the tests free of
    /// a runtime while still exercising the same code path.
    trait NowOrNever {
        fn now_or_never_for_test(self) -> VerificationOutcome;
    }

    impl NowOrNever for BoxFut<'_, Result<VerificationOutcome, String>> {
        fn now_or_never_for_test(self) -> VerificationOutcome {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("runtime")
                .block_on(self)
                .expect("verification ran")
        }
    }

    // -- what the command said -------------------------------------------

    /// A check script that writes the given lines to stdout and/or stderr and exits with
    /// `code`, plus the argv that runs it. This is the shape a real check has: a small
    /// program that prints its findings and sets an exit status.
    fn check_script(
        dir: &Path,
        name: &str,
        stdout_lines: &[String],
        stderr_lines: &[String],
        code: i32,
    ) -> Vec<String> {
        if cfg!(windows) {
            let path = dir.join(format!("{name}.bat"));
            let mut body = String::from("@echo off\r\n");
            for line in stdout_lines {
                body.push_str(&format!("echo {line}\r\n"));
            }
            for line in stderr_lines {
                body.push_str(&format!("echo {line} 1>&2\r\n"));
            }
            body.push_str(&format!("exit /b {code}\r\n"));
            std::fs::write(&path, body).expect("check script");
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                path.display().to_string(),
            ]
        } else {
            let path = dir.join(format!("{name}.sh"));
            let mut body = String::from("#!/bin/sh\n");
            for line in stdout_lines {
                body.push_str(&format!("echo '{line}'\n"));
            }
            for line in stderr_lines {
                body.push_str(&format!("echo '{line}' >&2\n"));
            }
            body.push_str(&format!("exit {code}\n"));
            std::fs::write(&path, body).expect("check script");
            vec!["sh".to_string(), path.display().to_string()]
        }
    }

    fn lines(items: &[&str]) -> Vec<String> {
        items.iter().map(|item| item.to_string()).collect()
    }

    /// The finding this exists for: a check that fails and *says why* must have that
    /// why in its own result, or the only actor who can fix the work is told a size.
    #[test]
    fn a_failing_command_records_what_it_said() {
        let dir = temp_dir("capture");
        let argv = check_script(
            &dir,
            "check",
            &lines(&["E: sections 1-4 missing; b2 FAIL", "build b2: FAIL"]),
            &lines(&["warning: unused reference"]),
            1,
        );
        let outcome = ProcessVerifier::with_timeout_ms(5_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        assert_eq!(outcome.verdict, Verdict::Failed);

        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("the command evidence carries a summary");
        assert!(
            summary.contains("E: sections 1-4 missing; b2 FAIL"),
            "the record must carry the command's own words: {summary}"
        );
        assert!(summary.contains("build b2: FAIL"), "{summary}");
        // The record still states the numbers it used to state.
        assert!(summary.contains("byte(s) of stdout"), "{summary}");
        assert!(summary.contains("byte(s) of stderr"), "{summary}");

        let quoted = selected_stream(summary).expect("a stream to quote");
        assert_eq!(quoted.name, "stdout", "stdout wins when it has anything");
        assert!(
            quoted.body.contains("sections 1-4 missing"),
            "{}",
            quoted.body
        );
        assert!(!quoted.truncated, "{}", quoted.describe());
        // The whole summary has to stay inside the schema's 4096-character ceiling.
        assert!(summary.chars().count() <= 4_096, "{}", summary.len());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A check that says 12 000 characters' worth of things is still a check whose
    /// finding is the part that says something failed: the failing lines and their
    /// context are kept, the cut is stated, nothing else leaks in.
    #[test]
    fn an_oversized_finding_keeps_its_head_and_never_echoes_a_credential() {
        let dir = temp_dir("capture-long");
        let mut stdout = lines(&[
            "E: sections 1-4 missing; b2 FAIL",
            "OPENAI_API_KEY=sk-live-abcdef0123456789",
            "Authorization: Bearer abcdef0123456789",
            "GH_TOKEN=ghp_0123456789abcdef",
        ]);
        for index in 0..400 {
            stdout.push(format!("filler line {index} of the build log"));
        }
        let argv = check_script(&dir, "check", &stdout, &[], 1);
        let outcome = ProcessVerifier::with_timeout_ms(5_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();

        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary")
            .to_string();
        let quoted = selected_stream(&summary).expect("a stream to quote");
        assert!(quoted.truncated, "{}", quoted.describe());
        assert!(
            quoted.describe().contains(" of ") && quoted.describe().contains("characters"),
            "the marker says the text was cut: {}",
            quoted.describe()
        );
        assert!(
            quoted.failure_focused && quoted.describe().contains("failing lines kept"),
            "the failing line at the head of the run is what the capture kept: {}",
            quoted.describe()
        );
        // The kept text is the finding of the *whole* run: the parser normalises CRLF to
        // LF, so a few characters of line endings can disappear, which is why this is a
        // range and not an equality.
        assert!(
            quoted.captured_chars <= CAPTURE_CHARS && quoted.captured_chars > CAPTURE_CHARS / 2,
            "{}",
            quoted.describe()
        );
        assert!(
            quoted.total_chars > CAPTURE_CHARS * 4,
            "the run really was long: {}",
            quoted.total_chars
        );
        assert!(
            quoted.body.starts_with("E: sections 1-4 missing"),
            "{quoted:?}"
        );
        // The credential shapes never make it into the record, at any size.
        let record = serde_json::to_string(&outcome.result).expect("record");
        for secret in [
            "sk-live-abcdef0123456789",
            "abcdef0123456789",
            "ghp_0123456789abcdef",
        ] {
            assert!(!record.contains(secret), "{secret} reached the record");
        }
        assert!(
            summary.contains("credential-shaped string"),
            "the record says what it redacted: {summary}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_check_that_only_writes_to_stderr_is_quoted_from_stderr() {
        let dir = temp_dir("capture-stderr");
        let argv = check_script(
            &dir,
            "check",
            &[],
            &lines(&["E: sections 1-4 missing; b2 FAIL"]),
            1,
        );
        let outcome = ProcessVerifier::with_timeout_ms(5_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary");
        let quoted = selected_stream(summary).expect("a stream to quote");
        assert_eq!(quoted.name, "stderr", "only stderr had anything to say");
        assert!(quoted.body.contains("sections 1-4 missing"), "{quoted:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_command_that_says_nothing_records_no_stream_to_quote() {
        let captured = Captured::of(b"", b"");
        assert!(selected_stream(&captured.block()).is_none());
        assert_eq!(captured.redactions, 0);
    }

    #[test]
    fn the_selection_rule_and_the_markers_round_trip() {
        let captured = Captured::of(b"E: sections 1-4 missing; b2 FAIL\n", b"a warning\n");
        let block = captured.block();
        let streams = recorded_streams(&block);
        assert_eq!(streams.len(), 2, "{block}");
        assert_eq!(streams[0].name, "stdout");
        assert_eq!(streams[0].body, "E: sections 1-4 missing; b2 FAIL");
        assert_eq!(streams[1].name, "stderr");
        assert_eq!(streams[1].body, "a warning");
        assert_eq!(
            selected_stream(&block).map(|stream| stream.name),
            Some("stdout".to_string())
        );
        // A summary from another producer is not mined for text.
        assert!(recorded_streams("exit 1, 3950 byte(s) of stdout").is_empty());
        assert!(selected_stream("exit 1, 3950 byte(s) of stdout").is_none());
    }

    #[test]
    fn the_head_is_counted_in_characters_not_bytes() {
        let long: Vec<u8> = "文".repeat(CAPTURE_CHARS + 100).into_bytes();
        let captured = Captured::of(&long, b"");
        let quoted = selected_stream(&captured.block()).expect("a stream");
        assert_eq!(quoted.captured_chars, CAPTURE_CHARS);
        assert_eq!(quoted.total_chars, CAPTURE_CHARS + 100);
        assert!(quoted
            .describe()
            .contains(&format!("head {CAPTURE_CHARS} of")));
    }

    // -- a failing line behind a passing block ---------------------------

    /// The reported shape: a check that prints one block per artifact, the passing
    /// document first and long enough to fill the whole capture, the failing ones last.
    /// A capture that is nothing but the head holds only passes, so the failing lines
    /// have to be chosen by what they say rather than by where they sit.
    fn long_passing_block() -> Vec<String> {
        let mut stdout: Vec<String> = (0..50)
            .map(|index| format!("B report {index}: section {index} PASS"))
            .collect();
        let passing: usize = stdout.iter().map(|line| line.chars().count() + 1).sum();
        assert!(
            passing > CAPTURE_CHARS,
            "the test is only about this bug if the passing block exceeds the capture: {passing}"
        );
        stdout.push("E: sections 1-4 missing; b2 FAIL".to_string());
        stdout.push("C: citation 7 FAILED: source not answered".to_string());
        stdout
    }

    #[test]
    fn a_failure_behind_a_long_passing_block_is_what_the_capture_keeps() {
        let dir = temp_dir("capture-late-fail");
        let argv = check_script(&dir, "check", &long_passing_block(), &[], 1);
        let outcome = ProcessVerifier::with_timeout_ms(20_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        assert_eq!(outcome.verdict, Verdict::Failed);

        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary");
        let quoted = selected_stream(summary).expect("a stream to quote");
        assert!(
            quoted.total_chars > CAPTURE_CHARS,
            "the run really was longer than the capture: {}",
            quoted.describe()
        );
        assert!(
            quoted.failure_focused,
            "the capture chose by content: {}",
            quoted.describe()
        );
        assert!(
            quoted.body.contains("E: sections 1-4 missing; b2 FAIL"),
            "the failing document behind the passing block is the finding: {quoted:?}"
        );
        assert!(
            quoted.body.contains("C: citation 7 FAILED"),
            "every failing document is the finding: {quoted:?}"
        );
        assert!(
            quoted.body.contains("B report 0: section 0 PASS"),
            "the passing lines still fill what the failing ones leave: {quoted:?}"
        );
        assert!(
            quoted.captured_chars <= CAPTURE_CHARS,
            "{}",
            quoted.describe()
        );
        // The record says the capture was cut, and how — a marker that claims a head
        // would be a lie about what is in the block.
        assert!(
            quoted.describe().contains("failing lines kept"),
            "{}",
            quoted.describe()
        );
        assert!(quoted.truncated);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Both streams can carry the finding, and each is bounded and chosen on its own.
    #[test]
    fn a_failure_at_the_end_of_each_stream_survives_the_capture() {
        let dir = temp_dir("capture-late-fail-both");
        let stdout = long_passing_block();
        let stderr = long_passing_block();
        let argv = check_script(&dir, "check", &stdout, &stderr, 1);
        let outcome = ProcessVerifier::with_timeout_ms(20_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary");
        let streams = recorded_streams(summary);
        assert_eq!(streams.len(), 2, "{summary}");
        for stream in &streams {
            assert!(
                stream.body.contains("E: sections 1-4 missing; b2 FAIL"),
                "{} lost the failing document: {stream:?}",
                stream.name
            );
            assert!(
                stream.body.contains("C: citation 7 FAILED"),
                "{} lost the second failing document: {stream:?}",
                stream.name
            );
            assert!(stream.captured_chars <= CAPTURE_CHARS, "{}", stream.name);
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A capture with nothing to aim at is the head it always was — the earlier
    /// behaviour is preserved, marker and all.
    #[test]
    fn a_capture_without_a_failure_marker_keeps_its_head() {
        let dir = temp_dir("capture-no-marker");
        let stdout: Vec<String> = (0..200)
            .map(|index| format!("filler line {index} of a long build log"))
            .collect();
        let argv = check_script(&dir, "check", &stdout, &[], 1);
        let outcome = ProcessVerifier::with_timeout_ms(20_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary");
        let quoted = selected_stream(summary).expect("a stream to quote");
        assert!(!quoted.failure_focused, "{}", quoted.describe());
        assert!(
            quoted.body.starts_with("filler line 0 of a long build log"),
            "{quoted:?}"
        );
        assert!(
            quoted
                .describe()
                .starts_with(&format!("head {}", quoted.captured_chars)),
            "{}",
            quoted.describe()
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- a stream that floods --------------------------------------------

    /// A check that writes `bytes` of text to `stream` and then a last line, the way a
    /// runaway build log does. The text is generated once into a file so the test
    /// spends its time in the pipe reader rather than in a shell loop.
    fn flood_script(dir: &Path, name: &str, bytes: usize, streams: &[&str]) -> Vec<String> {
        let payload = dir.join(format!("{name}-payload.txt"));
        let mut body = String::with_capacity(bytes + 64);
        while body.len() < bytes {
            body.push_str("0123456789abcdef0123456789abcdef0123456789abcdef\n");
        }
        std::fs::write(&payload, body).expect("flood payload");
        if cfg!(windows) {
            let path = dir.join(format!("{name}.bat"));
            let mut script = String::from("@echo off\r\n");
            for stream in streams {
                let redirect = if *stream == "stderr" { " 1>&2" } else { "" };
                script.push_str(&format!("type \"{}\"{redirect}\r\n", payload.display()));
            }
            script.push_str("echo flood-done\r\nexit /b 0\r\n");
            std::fs::write(&path, script).expect("flood script");
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                path.display().to_string(),
            ]
        } else {
            let path = dir.join(format!("{name}.sh"));
            let mut script = String::from("#!/bin/sh\n");
            for stream in streams {
                let redirect = if *stream == "stderr" { " >&2" } else { "" };
                script.push_str(&format!("cat '{}'{redirect}\n", payload.display()));
            }
            script.push_str("echo flood-done\nexit 0\n");
            std::fs::write(&path, script).expect("flood script");
            vec!["sh".to_string(), path.display().to_string()]
        }
    }

    /// The reader keeps draining a stream that overruns its ceiling, so the command
    /// finishes; what it keeps is bounded, and the record says bytes were discarded.
    #[test]
    fn a_flooding_stream_is_bounded_and_still_drained() {
        let dir = temp_dir("flood");
        let argv = flood_script(&dir, "flood", CAPTURE_BYTES_PER_STREAM * 3, &["stdout"]);
        let started = Instant::now();
        let run = run_bounded(Path::new(&argv[0]), &argv[1..], &dir, 30_000).expect("a run");
        assert!(
            !run.timed_out,
            "a reader that stops reading would block the child and time it out"
        );
        assert!(
            started.elapsed() < Duration::from_secs(30),
            "the run finished on its own"
        );
        assert_eq!(run.exit_code, Some(0));
        assert!(
            run.stdout_total_bytes >= CAPTURE_BYTES_PER_STREAM * 3,
            "the whole stream was read: {} bytes",
            run.stdout_total_bytes
        );
        assert!(
            run.stdout.len() <= CAPTURE_BYTES_PER_STREAM,
            "kept {} bytes",
            run.stdout.len()
        );
        assert!(run.stdout_dropped > 0, "the overrun is recorded");
        assert!(run.output_complete, "the streams were drained to the end");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Neither stream can starve the other, and the two together stay inside the
    /// aggregate ceiling: memory does not grow with what the command printed.
    #[test]
    fn both_streams_are_bounded_and_together_stay_under_the_total_ceiling() {
        let dir = temp_dir("flood-both");
        let argv = flood_script(
            &dir,
            "flood-both",
            CAPTURE_BYTES_PER_STREAM * 2,
            &["stdout", "stderr"],
        );
        let run = run_bounded(Path::new(&argv[0]), &argv[1..], &dir, 30_000).expect("a run");
        assert!(!run.timed_out);
        assert!(run.stdout_total_bytes >= CAPTURE_BYTES_PER_STREAM);
        assert!(run.stderr_total_bytes >= CAPTURE_BYTES_PER_STREAM);
        assert!(run.stdout.len() <= CAPTURE_BYTES_PER_STREAM);
        assert!(run.stderr.len() <= CAPTURE_BYTES_PER_STREAM);
        assert!(
            run.stdout.len() + run.stderr.len() <= CAPTURE_BYTES_TOTAL,
            "{} + {} bytes kept",
            run.stdout.len(),
            run.stderr.len()
        );
        assert!(run.stdout_dropped > 0 && run.stderr_dropped > 0);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A run whose output overran the capture is not evidence of anything, even when
    /// the command exits 0: the check is a check only while its output is inspectable.
    #[test]
    fn a_pass_that_floods_its_output_is_never_verified() {
        let dir = temp_dir("flood-verdict");
        let argv = flood_script(&dir, "flood", CAPTURE_BYTES_PER_STREAM * 2, &["stdout"]);
        let outcome = ProcessVerifier::with_timeout_ms(30_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        assert_eq!(
            outcome.verdict,
            Verdict::Inconclusive,
            "an uninspectable run cannot pass, and it judged nothing (D4.5-A8): {}",
            outcome.result
        );
        let codes: Vec<String> = outcome.result["reasonCodes"]
            .as_array()
            .map(|codes| {
                codes
                    .iter()
                    .filter_map(|code| code["code"].as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        assert!(
            codes.iter().any(|code| code == "verifier_output_limit"),
            "{codes:?}"
        );
        let summary = outcome.result["evidence"][0]["summary"]
            .as_str()
            .expect("summary");
        assert!(
            summary.contains("capture limit"),
            "the record says why the run is not a pass: {summary}"
        );
        assert_eq!(outcome.result["evidence"][0]["confirms"], "fail");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- the environment a check inherits --------------------------------

    /// Sets variables for one test and puts the process back the way it was, so a fake
    /// key never outlives the test that needed it.
    struct EnvGuard {
        saved: Vec<(String, Option<std::ffi::OsString>)>,
    }

    impl EnvGuard {
        fn set(pairs: &[(&str, &str)]) -> EnvGuard {
            let saved = pairs
                .iter()
                .map(|(name, _)| (name.to_string(), std::env::var_os(name)))
                .collect();
            for (name, value) in pairs {
                std::env::set_var(name, value);
            }
            EnvGuard { saved }
        }
    }

    impl Drop for EnvGuard {
        fn drop(&mut self) {
            for (name, value) in &self.saved {
                match value {
                    Some(value) => std::env::set_var(name, value),
                    None => std::env::remove_var(name),
                }
            }
        }
    }

    /// A check that says, for each variable, whether the child could see it — and whose
    /// own output proves the command still ran normally.
    fn presence_script(dir: &Path, name: &str, variables: &[&str]) -> Vec<String> {
        if cfg!(windows) {
            let path = dir.join(format!("{name}.bat"));
            let mut body = String::from("@echo off\r\necho check ran\r\n");
            for variable in variables {
                body.push_str(&format!(
                    "if defined {variable} (echo SEEN:{variable}) else (echo UNSEEN:{variable})\r\n"
                ));
            }
            body.push_str("exit /b 0\r\n");
            std::fs::write(&path, body).expect("presence script");
            vec![
                "cmd".to_string(),
                "/c".to_string(),
                path.display().to_string(),
            ]
        } else {
            let path = dir.join(format!("{name}.sh"));
            let mut body = String::from("#!/bin/sh\necho 'check ran'\n");
            for variable in variables {
                body.push_str(&format!(
                    "if [ -n \"${{{variable}+x}}\" ]; then echo 'SEEN:{variable}'; else echo 'UNSEEN:{variable}'; fi\n"
                ));
            }
            body.push_str("exit 0\n");
            std::fs::write(&path, body).expect("presence script");
            vec!["sh".to_string(), path.display().to_string()]
        }
    }

    /// The product's own key, the providers' keys, and anything an operator named like a
    /// credential are not the check's business: a check that prints them must find
    /// nothing, while everything else it needs (PATH, its own workspace) and a
    /// non-secret name that merely contains a word like `APIKEY` are still inherited.
    #[test]
    fn a_verification_child_cannot_read_a_product_or_provider_key() {
        // No credential prefix anywhere: this is about a value the harness must not
        // hand over, not about what the redactor would have caught. One value per
        // variable, so a leak names the variable it came from.
        let denied = [
            ("DSH_PET_HARNESS_API_KEY", "not-a-key-just-a-test-value-01"),
            ("OPENAI_API_KEY", "not-a-key-just-a-test-value-02"),
            ("ANTHROPIC_API_KEY", "not-a-key-just-a-test-value-03"),
            ("DEEPSEEK_API_KEY", "not-a-key-just-a-test-value-04"),
            // The names nobody can enumerate: the operator's own key variable, and a
            // token that is not a provider key at all.
            ("MY_OWN_SECRET", "not-a-key-just-a-test-value-05"),
            ("MY_TOKEN", "not-a-key-just-a-test-value-06"),
            ("Prod_DB_Password", "not-a-key-just-a-test-value-07"),
            ("MY_CREDENTIALS", "not-a-key-just-a-test-value-08"),
            // The two shapes a verification child used to be handed while an `exec.run`
            // child refused them: `_APIKEY` is one word, and `KUBECONFIG` names a file of
            // credentials without spelling like one.
            ("MYTOOL_APIKEY", "not-a-key-just-a-test-value-09"),
            ("KUBECONFIG", "not-a-key-just-a-test-value-10"),
        ];
        // Not a credential by shape: a check that legitimately uses a variable named
        // like this keeps it.
        let allowed = ("APIKEY", "public-and-harmless");
        let guard = EnvGuard::set(&denied);
        let allowed_guard = EnvGuard::set(&[allowed]);
        let mut variables: Vec<&str> = denied.iter().map(|(name, _)| *name).collect();
        variables.push(allowed.0);
        variables.push("PATH");
        let dir = temp_dir("env");
        let argv = presence_script(&dir, "env-check", &variables);
        let outcome = ProcessVerifier::with_timeout_ms(20_000)
            .verify(context(&dir, argv, 0))
            .now_or_never_for_test();
        assert_eq!(
            outcome.verdict,
            Verdict::Verified,
            "the check itself must still run: {}",
            outcome.result
        );
        let record = serde_json::to_string(&outcome.result).expect("record");
        for (variable, _) in denied {
            assert!(
                record.contains(&format!("UNSEEN:{variable}")),
                "the child still saw {variable}: {record}"
            );
        }
        assert!(
            record.contains("SEEN:PATH"),
            "the check still inherits what it needs to run: {record}"
        );
        assert!(
            record.contains("SEEN:APIKEY"),
            "a non-secret name is not dropped for containing a word: {record}"
        );
        for (variable, value) in denied {
            assert!(
                !record.contains(value),
                "{variable} reached the record: {record}"
            );
        }
        assert!(!record.contains(allowed.1), "{record}");
        assert!(
            record.contains("check ran"),
            "the command's own output is still captured: {record}"
        );
        drop(allowed_guard);
        drop(guard);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The rule is by shape, matched case-insensitively (Windows environment blocks do),
    /// so a name nobody listed — the operator's `MY_OWN_SECRET`, a registry's `MY_TOKEN`
    /// — is still not handed to a check, and ordinary names are not caught by it.
    #[test]
    fn the_environment_denylist_covers_the_product_and_the_provider_family() {
        for name in VERIFICATION_ENV_DENYLIST {
            assert!(is_denied_env(name), "{name}");
            assert!(
                is_denied_env(&name.to_lowercase()),
                "names are compared case-insensitively: {name}"
            );
        }
        for name in [
            "GEMINI_API_KEY",
            "Some_Provider_Api_Key",
            // The gap this test exists for: a key the operator named themselves, and a
            // credential that is not a key at all.
            "MY_OWN_SECRET",
            "my_own_secret",
            "MY_TOKEN",
            "My_Token",
            "MY_PASSWORD",
            "MY_CREDENTIAL",
            "MY_CREDENTIALS",
            "DEPLOY_KEY",
            "SIGNING_SECRET",
            // `…_APIKEY` and a bare `KUBECONFIG`: shapes the shared rule refuses and this
            // child used to pass through.
            "MYTOOL_APIKEY",
            "MyTool_ApiKey",
            "KUBECONFIG",
            "kubeconfig",
        ] {
            assert!(is_denied_env(name), "{name} is a credential by its name");
        }
        for name in [
            "PATH",
            "HOME",
            "USERPROFILE",
            "PET_VERIFIER_TIMEOUT_MS",
            // A word, not a suffix, and not a naming convention for a secret.
            "APIKEY",
            "SECRET_PATH",
            "TOKEN_LIMIT",
            // The exact names are matched whole, not as a prefix.
            "KUBECONFIG_PATH",
        ] {
            assert!(!is_denied_env(name), "{name} is not a credential");
        }
    }

    /// One rule, two children. `exec.run`'s child is refused a name by an allow-list **and**
    /// the shape predicate; a verification child inherits everything the shape predicate and
    /// the verifier's own denylist do not refuse. The polarities differ on purpose, so what
    /// this pins is the direction that has to hold: a name the shape rule calls a credential
    /// is refused by the verification child too, and a name this child refuses without a
    /// shape must be one of the names it lists.
    ///
    /// `…_APIKEY` and `KUBECONFIG` are in the table because the two children used to answer
    /// differently about them: the tool child stripped them, the check inherited them.
    #[test]
    fn the_credential_shape_rule_is_the_same_for_both_children() {
        use pet_kernel::exec_env::{is_credential_shaped, ALLOWED_NAMES};
        // (name, credential-shaped)
        const TABLE: &[(&str, bool)] = &[
            // The suffix families, in both spellings.
            ("AGNES_API_KEY", true),
            ("agnes_api_key", true),
            ("MY_OWN_TOKEN", true),
            ("SIGNING_SECRET", true),
            ("Prod_DB_Password", true),
            ("MY_CREDENTIAL", true),
            ("MY_CREDENTIALS", true),
            // The two families that had drifted apart.
            ("MYTOOL_APIKEY", true),
            ("MyTool_ApiKey", true),
            ("KUBECONFIG", true),
            ("kubeconfig", true),
            ("AWS_SESSION_TOKEN", true),
            // Words, paths and names that merely contain a credential word.
            ("PATH", false),
            ("HOME", false),
            ("USERPROFILE", false),
            ("APIKEY", false),
            ("SECRET_PATH", false),
            ("TOKEN_LIMIT", false),
            ("KUBECONFIG_PATH", false),
            ("PET_VERIFIER_TIMEOUT_MS", false),
        ];
        for (name, shaped) in TABLE {
            assert_eq!(
                is_credential_shaped(name),
                *shaped,
                "the shared predicate's answer for {name} changed"
            );
            if *shaped {
                assert!(
                    is_denied_env(name),
                    "{name} is credential-shaped, so the verification child must refuse it \
                     too — a check may not read what a tool child is refused"
                );
            } else if is_denied_env(name) {
                assert!(
                    VERIFICATION_ENV_DENYLIST
                        .iter()
                        .any(|listed| listed.eq_ignore_ascii_case(name)),
                    "{name} is refused here without being credential-shaped and without \
                     being one of the names this verifier lists"
                );
            }
        }
        // What makes a child work is kept by both: no name either child is meant to pass on
        // may fall into a credential rule.
        for name in ALLOWED_NAMES {
            assert!(
                !is_credential_shaped(name),
                "{name} is handed to a tool child, so it cannot be credential-shaped"
            );
            assert!(
                !is_denied_env(name),
                "{name} is part of a working child's environment, so a check keeps it too"
            );
        }
    }

    /// The ceilings count exactly: a stream at its limit is kept whole and is not an
    /// overrun, and the byte past it is dropped and counted.
    #[test]
    fn the_byte_ceilings_count_exactly() {
        let budget = AtomicUsize::new(CAPTURE_BYTES_TOTAL);
        let sink = Mutex::new(StreamSink::new());
        keep(&sink, &budget, &vec![b'x'; CAPTURE_BYTES_PER_STREAM]);
        {
            let state = lock(&sink);
            assert_eq!(state.head.len(), CAPTURE_BYTES_PER_STREAM);
            assert_eq!(state.seen, CAPTURE_BYTES_PER_STREAM);
            assert_eq!(state.dropped, 0, "exactly at the ceiling is not over it");
        }
        keep(&sink, &budget, b"x");
        let state = lock(&sink);
        assert_eq!(state.head.len(), CAPTURE_BYTES_PER_STREAM);
        assert_eq!(state.seen, CAPTURE_BYTES_PER_STREAM + 1);
        assert_eq!(state.dropped, 1, "the byte past the ceiling is counted");
        assert_eq!(
            budget.load(Ordering::Acquire),
            CAPTURE_BYTES_TOTAL - CAPTURE_BYTES_PER_STREAM,
            "what one stream took is gone from the aggregate budget"
        );
    }

    // -- the artifacts verifier -------------------------------------------

    fn artifacts_context(dir: &Path, artifacts: Vec<ArtifactEntry>) -> VerifyContext {
        let mut ctx = context(dir, Vec::new(), 0);
        ctx.spec.mode = pet_kernel::VerifyMode::Artifacts;
        ctx.spec.artifacts = artifacts;
        ctx
    }

    /// A stand-in for `pet-harness verify-artifacts`: a program that prints what the test
    /// wants the checker to say. Real checks are covered by the integration tests; these
    /// cover what the *verifier* does with what a checker says.
    fn fake_checker(dir: &Path, name: &str, stdout_lines: &[String], code: i32) -> PathBuf {
        if cfg!(windows) {
            let path = dir.join(format!("{name}.bat"));
            let mut body = String::from("@echo off\r\n");
            for line in stdout_lines {
                body.push_str(&format!("echo {line}\r\n"));
            }
            body.push_str(&format!("exit /b {code}\r\n"));
            std::fs::write(&path, body).expect("fake checker");
            path
        } else {
            let path = dir.join(format!("{name}.sh"));
            let mut body = String::from("#!/bin/sh\n");
            for line in stdout_lines {
                body.push_str(&format!("echo '{line}'\n"));
            }
            body.push_str(&format!("exit {code}\n"));
            std::fs::write(&path, body).expect("fake checker");
            path
        }
    }

    fn report_json(checked: usize, ok: bool, checks: Vec<serde_json::Value>) -> String {
        json!({
            "version": ARTIFACT_WIRE_VERSION,
            "ok": ok,
            "checkerVersion": "test-checker",
            "scope": ARTIFACT_SCOPE_NOTE,
            "checked": checked,
            "failures": checks
                .iter()
                .filter(|check| check["status"] != json!("ok"))
                .count(),
            "checks": checks,
        })
        .to_string()
    }

    /// The record an artifacts pass produces: a narrower claim than task completion, the
    /// scope sentence, and one evidence item per file with the digests the checker read.
    #[test]
    fn an_artifacts_pass_is_recorded_as_landing_and_structure_only() {
        let dir = temp_dir("artifacts-pass");
        let file = dir.join("report.txt");
        std::fs::write(&file, "done\n").expect("write");
        let digest = sha256_digest(b"done\n");
        let report = report_json(
            1,
            true,
            vec![json!({
                "path": file.display().to_string(),
                "kind": "text",
                "status": "ok",
                "expectedDigest": digest,
                "observedDigest": digest,
                "bytes": 5,
                "detail": "5 characters of UTF-8 text, non-empty",
            })],
        );
        let exe = fake_checker(&dir, "pass", &[report], 0);
        let ctx = artifacts_context(
            &dir,
            vec![ArtifactEntry::new(
                file.display().to_string(),
                Some(digest.clone()),
            )],
        );
        let outcome = ArtifactVerifier::with_exe(&exe)
            .with_timeout_ms(20_000)
            .verify(ctx)
            .now_or_never_for_test();
        assert_eq!(outcome.verdict, Verdict::Verified, "{}", outcome.result);
        let result = &outcome.result;
        assert_eq!(result["claim"]["claimKind"], "artifact_built");
        assert_eq!(result["verifier"]["independence"], "separate_process");
        assert_eq!(result["selfReportUsedAsEvidence"], false);
        let notes = result["notes"].as_str().expect("notes");
        assert!(notes.contains(ARTIFACT_SCOPE_NOTE), "{notes}");
        // The command evidence names the checker that ran, and the artifact has its own
        // item carrying both digests.
        assert_eq!(result["evidence"][0]["kind"], "command_output");
        assert_eq!(result["evidence"][0]["exitCode"], 0);
        let artifact = result["evidence"]
            .as_array()
            .expect("evidence")
            .iter()
            .find(|item| item["artifactRef"] == json!(file.display().to_string()))
            .expect("artifact evidence")
            .clone();
        assert_eq!(artifact["confirms"], "match");
        assert_eq!(artifact["digest"], json!(digest));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A checker that says something about a different set of files is not evidence about
    /// these artifacts, whatever its verdict claims.
    #[test]
    fn a_report_that_does_not_describe_the_manifest_is_not_a_pass() {
        let dir = temp_dir("artifacts-mismatch");
        let file = dir.join("report.txt");
        std::fs::write(&file, "done\n").expect("write");
        // The report claims two files were checked; the manifest named one.
        let report = report_json(2, true, Vec::new());
        let exe = fake_checker(&dir, "mismatch", &[report], 0);
        let ctx = artifacts_context(
            &dir,
            vec![ArtifactEntry::new(file.display().to_string(), None)],
        );
        let outcome = ArtifactVerifier::with_exe(&exe)
            .with_timeout_ms(20_000)
            .verify(ctx)
            .now_or_never_for_test();
        // A report about a different file set is not a judgement about these artifacts:
        // since D4.5-A8 that is `Inconclusive` (nothing usable judged), not `Failed`
        // (which now means the checker did judge, and said no).
        assert_eq!(outcome.verdict, Verdict::Inconclusive, "{}", outcome.result);
        let codes: Vec<String> = outcome.result["reasonCodes"]
            .as_array()
            .expect("codes")
            .iter()
            .filter_map(|code| code["code"].as_str().map(str::to_string))
            .collect();
        assert!(
            codes.iter().any(|code| code == "artifact_check_unreadable"),
            "{codes:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// An empty manifest is the "the turn wrote nothing" case: the checker is still asked
    /// (one place decides), and its answer is not a pass.
    #[test]
    fn an_empty_artifact_list_is_never_verified() {
        let dir = temp_dir("artifacts-empty");
        let report = report_json(0, false, Vec::new());
        let exe = fake_checker(&dir, "empty", &[report], 1);
        let outcome = ArtifactVerifier::with_exe(&exe)
            .with_timeout_ms(20_000)
            .verify(artifacts_context(&dir, Vec::new()))
            .now_or_never_for_test();
        assert_eq!(outcome.verdict, Verdict::Failed, "{}", outcome.result);
        let codes: Vec<String> = outcome.result["reasonCodes"]
            .as_array()
            .expect("codes")
            .iter()
            .filter_map(|code| code["code"].as_str().map(str::to_string))
            .collect();
        assert!(
            codes.iter().any(|code| code == "no_artifacts_written"),
            "{codes:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Two verifications in one process must not read each other's manifest.
    ///
    /// Two sessions of one harness can reach verification at the same instant, and
    /// `verification:t1` is not a unique name across them. When the manifest file was
    /// named from the attempt id, the pid and the clock only, one turn's checker read the
    /// other turn's expectations — a wrong verdict produced by a shared temp file, not by
    /// anything the model did.
    #[test]
    fn each_verification_checks_its_own_manifest() {
        let dir = temp_dir("artifacts-parallel");
        // Echoes the manifest it was handed to stderr and exits without a report, so the
        // record quotes back exactly which expectations this checker saw.
        let exe = if cfg!(windows) {
            let path = dir.join("echo-manifest.bat");
            std::fs::write(&path, "@echo off\r\ntype %3 1>&2\r\nexit /b 2\r\n")
                .expect("echo checker");
            path
        } else {
            let path = dir.join("echo-manifest.sh");
            std::fs::write(&path, "#!/bin/sh\ncat \"$3\" >&2\nexit 2\n").expect("echo checker");
            path
        };
        let barrier = std::sync::Arc::new(std::sync::Barrier::new(8));
        let mut handles = Vec::new();
        for index in 0..8 {
            let dir = dir.clone();
            let exe = exe.clone();
            let barrier = barrier.clone();
            handles.push(std::thread::spawn(move || {
                let body = format!("body {index}\n");
                let file = dir.join(format!("report-{index}.txt"));
                std::fs::write(&file, &body).expect("artifact");
                let ctx = artifacts_context(
                    &dir,
                    vec![ArtifactEntry::new(
                        file.display().to_string(),
                        Some(sha256_digest(body.as_bytes())),
                    )],
                );
                barrier.wait();
                let outcome = ArtifactVerifier::with_exe(&exe)
                    .with_timeout_ms(20_000)
                    .verify(ctx)
                    .now_or_never_for_test();
                // The record is JSON, so paths are backslash-escaped: compare the file
                // name, which is unique per verification, rather than the full path.
                (
                    index,
                    serde_json::to_string(&outcome.result).expect("record"),
                )
            }));
        }
        for handle in handles {
            let (index, record) = handle.join().expect("thread");
            assert!(
                record.contains(&format!("report-{index}.txt")),
                "verification {index} did not read its own manifest: {record}"
            );
            for other in 0..8 {
                if other == index {
                    continue;
                }
                assert!(
                    !record.contains(&format!("report-{other}.txt")),
                    "verification {index} read verification {other}'s manifest: {record}"
                );
            }
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The artifacts checker inherits the same scrubbed environment as every other
    /// verification child: a credential-shaped name never reaches it, and everything it
    /// needs to run does.
    #[test]
    fn the_artifacts_checker_cannot_read_a_product_or_provider_key() {
        let denied = [
            ("OPENAI_API_KEY", "not-a-key-just-a-test-value-21"),
            ("MY_OWN_SECRET", "not-a-key-just-a-test-value-22"),
            ("Prod_DB_Password", "not-a-key-just-a-test-value-23"),
        ];
        let guard = EnvGuard::set(&denied);
        let allowed_guard = EnvGuard::set(&[("APIKEY", "public-and-harmless")]);
        let dir = temp_dir("artifacts-env");
        let mut lines: Vec<String> = Vec::new();
        if cfg!(windows) {
            lines.push(String::new());
        }
        let mut names: Vec<&str> = denied.iter().map(|(name, _)| *name).collect();
        names.push("PATH");
        names.push("APIKEY");
        let mut script = Vec::new();
        for name in &names {
            if cfg!(windows) {
                // The redirect belongs on each branch: one written after the closing
                // paren applies to the `else` block only, and the `SEEN` line would go
                // to a stdout this test does not quote.
                script.push(format!(
                    "if defined {name} (echo SEEN:{name} 1>&2) else (echo UNSEEN:{name} 1>&2)"
                ));
            } else {
                script.push(format!(
                    "if [ -n \"${{{name}+x}}\" ]; then echo 'SEEN:{name}'; else echo 'UNSEEN:{name}'; fi"
                ));
            }
        }
        // The checker fails (exit 2, no report), which is the path that quotes its own
        // words into the record — the only way a test can see what it was given.
        let exe = if cfg!(windows) {
            let path = dir.join("env.bat");
            let mut body = String::from("@echo off\r\n");
            for line in &script {
                body.push_str(&format!("{line} 1>&2\r\n"));
            }
            body.push_str("exit /b 2\r\n");
            std::fs::write(&path, body).expect("env script");
            path
        } else {
            let path = dir.join("env.sh");
            let mut body = String::from("#!/bin/sh\n");
            for line in &script {
                body.push_str(&format!("{line} >&2\n"));
            }
            body.push_str("exit 2\n");
            std::fs::write(&path, body).expect("env script");
            path
        };
        let file = dir.join("report.txt");
        std::fs::write(&file, "x\n").expect("write");
        let outcome = ArtifactVerifier::with_exe(&exe)
            .with_timeout_ms(20_000)
            .verify(artifacts_context(
                &dir,
                vec![ArtifactEntry::new(file.display().to_string(), None)],
            ))
            .now_or_never_for_test();
        // The checker printed no readable report, so it judged nothing (D4.5-A8 keeps
        // that apart from a judgement); what this test asserts is the environment.
        assert_eq!(outcome.verdict, Verdict::Inconclusive, "{}", outcome.result);
        let record = serde_json::to_string(&outcome.result).expect("record");
        for (name, value) in denied {
            assert!(
                record.contains(&format!("UNSEEN:{name}")),
                "the artifacts checker still saw {name}: {record}"
            );
            assert!(!record.contains(value), "{name} reached the record");
        }
        assert!(
            record.contains("SEEN:PATH"),
            "the checker still inherits what it needs to run: {record}"
        );
        assert!(
            record.contains("SEEN:APIKEY"),
            "a name that merely looks unusual is not dropped: {record}"
        );
        drop(guard);
        drop(allowed_guard);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
