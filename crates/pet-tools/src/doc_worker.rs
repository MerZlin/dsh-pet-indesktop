//! The document worker: the long parse, in a process that can be killed (W14-D3).
//!
//! B07 (see `evidence/45/H0-FIX-W5A-2026-11-15.md` §④) was recorded as a defect the lane chose
//! not to fix: `doc.read` extracted PDF text on `tokio::task::spawn_blocking`, and that pool has
//! no cancel hook. The record also named what would end it — a worker process — and this module
//! is the transport half of that change. The parse itself stays where it was (the `pdf_extract`
//! and OOXML readers this crate already had, or the product's QtPdf/RapidOCR worker); what
//! changes is *which process* runs it and who can stop it.
//!
//! Five rules, one per way this goes wrong:
//!
//! * **The declaration is argv and capabilities, never a hope.** A command is a list; nothing is
//!   re-split or expanded. What the helper can do (text layer / render / OCR) is declared by the
//!   host, and the answer repeats it — a text-layer-only worker must not produce an answer whose
//!   `ocr.available` is true.
//! * **Nothing inherited.** The child gets `pet_kernel::exec_env::exec_environment()` (the same
//!   allow-list `exec.run` uses). A document has no business seeing the provider key.
//! * **The tree dies with the call.** The child is created suspended inside a Job Object before
//!   it runs (the `exec.run` machinery, `process_tree`), so a deadline or a cancel reaches
//!   everything it started — including the OCR grandchild the product worker spawns.
//! * **Readers are drained, not abandoned.** Kill first, then reap, then join both pipe readers.
//!   A pipe nobody drains is how the old code hung on output it was already refusing.
//! * **Failure is diagnosed.** "It exited 3 and wrote this" beats "the read failed": every path
//!   carries the exit code, the bounded stderr tail and, when the protocol broke, which line did.
//!
//! Wire format: one JSON object per line on stdout (never mixed with logs — those go to stderr),
//! `type:"progress"` lines while work happens and exactly one `type:"reply"` line at the end. The
//! product's helper (`pet/document_worker.py`) and this build's own `document-worker` subcommand
//! speak the same format, so one transport drives both.

use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::ErrorClass;
use pet_kernel::CancelToken;

use crate::child_wire::{ChildWire, WireFault};

/// Protocol version this build writes. A helper that speaks another one is refused, not guessed
/// at: a document parse that half-succeeds is worse than one that says it could not run.
pub const DOC_WORKER_PROTOCOL: u64 = 1;

/// How much of the helper's stdout is read. Pages of OCR text are not small, but a reply larger
/// than this is not one.
pub const DOC_WORKER_REPLY_LIMIT_BYTES: usize = 8 * 1024 * 1024;

/// How much of the helper's stderr is kept for the diagnosis.
const DOC_WORKER_STDERR_LIMIT_BYTES: usize = 8 * 1024;

/// A request is paths, page numbers and limits. Anything bigger means the caller is confused,
/// and a helper that never reads stdin would block the write, so the write stays bounded.
const DOC_WORKER_REQUEST_LIMIT_BYTES: usize = 64 * 1024;

/// The inactivity window a declaration gets when it does not name one.
pub const DOC_WORKER_DEFAULT_TIMEOUT_MS: u64 = 8_000;

/// The largest inactivity window a declaration may ask for, a sanity ceiling rather than a total
/// duration cap: a worker that keeps sending progress frames or output is not stopped by
/// wall-clock time. A caller that needs an absolute bound passes an explicit deadline instead.
pub const DOC_WORKER_MAX_TIMEOUT_MS: u64 = 24 * 60 * 60 * 1000;

/// How many pages one request may ask for.
pub const DOC_WORKER_MAX_PAGES_PER_BATCH: usize = 20;

/// Where a page's text came from.
///
/// The closed set the plan names (`D3`): a page's basis is one of these and nothing else, so
/// "the text is empty" can never be read as "the document says nothing".
pub const BASES: [&str; 5] = [
    "text_layer",
    "ocr_text",
    "native_image",
    "unreadable",
    "empty_page",
];

/// What the worker says it can do. Declared, never inferred.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct WorkerCapabilities {
    /// The PDF/DOCX text layer is readable (every worker has to do this much).
    pub text_layer: bool,
    /// Pages can be rendered to an image.
    pub render: bool,
    /// Recognised text can come back, with the rendered image's digest.
    pub ocr: bool,
}

/// One declared document backend.
///
/// Two instances exist in a real deployment and they are not interchangeable: the product's
/// Python worker (QtPdf + RapidOCR, `render`/`ocr` true) and this build's own
/// `document-worker` subcommand (the same `pdf_extract`/OOXML readers, text layer only). The
/// answer always says which one ran, because "the scan was read" and "the text layer was read"
/// are different facts about the same file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DocumentWorker {
    /// What to call this backend in diagnostics: `pet-harness` or `pet`.
    pub label: String,
    /// argv of the helper; `argv[0]` is the program.
    pub command: Vec<String>,
    /// The formats this worker claims. Only formats something routes are accepted.
    pub formats: Vec<String>,
    pub capabilities: WorkerCapabilities,
    /// How many pages one request may carry.
    pub max_pages: usize,
    /// The helper's inactivity window: it is stopped only after this long with no progress frame
    /// and no stdout growth. The tool's explicit deadline, when given, is separate.
    pub timeout_ms: u64,
}

impl DocumentWorker {
    /// Reads one `documentWorker` declaration.
    ///
    /// Strict on purpose: every field a request depends on is required or has a documented
    /// default, and anything else is refused with the reason — a declaration this build cannot
    /// honour must not become a worker that always fails.
    pub fn parse(section: &Value) -> Result<DocumentWorker, String> {
        let Some(object) = section.as_object() else {
            return Err(
                "documentWorker must be an object: {command, formats?, render?, ocr?, maxPages?, \
                 timeoutMs?}"
                    .to_string(),
            );
        };
        let command = parse_argv(object.get("command"))?;
        let formats = match object.get("formats") {
            None | Some(Value::Null) => vec!["pdf".to_string(), "docx".to_string()],
            Some(Value::Array(items)) => {
                let mut formats = Vec::with_capacity(items.len());
                for item in items {
                    let Some(name) = item.as_str().map(str::trim).filter(|n| !n.is_empty()) else {
                        return Err(
                            "documentWorker.formats must be an array of format names".to_string()
                        );
                    };
                    if !crate::doc_worker::ROUTED_FORMATS.contains(&name) {
                        return Err(format!(
                            "documentWorker.formats names {name:?}, which nothing routes. The \
                             routed formats are {}",
                            crate::doc_worker::ROUTED_FORMATS.join(", ")
                        ));
                    }
                    formats.push(name.to_string());
                }
                if formats.is_empty() {
                    return Err(
                        "documentWorker.formats is empty: a worker that claims no format is \
                         never used"
                            .to_string(),
                    );
                }
                formats
            }
            Some(other) => {
                return Err(format!(
                    "documentWorker.formats must be an array of strings; got {other}"
                ))
            }
        };
        let text_layer = flag(object, "textLayer", true)?;
        let render = flag(object, "render", false)?;
        let ocr = flag(object, "ocr", false)?;
        if ocr && !render {
            return Err(
                "documentWorker declares ocr without render. Recognised text without the image \
                 it came from cannot be traced back to a page, so this build refuses the \
                 declaration instead of trusting the flag"
                    .to_string(),
            );
        }
        let max_pages = match object.get("maxPages") {
            None | Some(Value::Null) => 5usize,
            Some(value) => match value.as_u64() {
                Some(number)
                    if number >= 1 && number as usize <= DOC_WORKER_MAX_PAGES_PER_BATCH =>
                {
                    number as usize
                }
                _ => {
                    return Err(format!(
                        "documentWorker.maxPages must be 1..={DOC_WORKER_MAX_PAGES_PER_BATCH}; \
                         got {value}"
                    ))
                }
            },
        };
        let timeout_ms = match object.get("timeoutMs") {
            None | Some(Value::Null) => DOC_WORKER_DEFAULT_TIMEOUT_MS,
            Some(value) => match value.as_u64() {
                Some(number) if (100..=DOC_WORKER_MAX_TIMEOUT_MS).contains(&number) => number,
                _ => {
                    return Err(format!(
                        "documentWorker.timeoutMs must be 100..={DOC_WORKER_MAX_TIMEOUT_MS}; got \
                         {value}"
                    ))
                }
            },
        };
        Ok(DocumentWorker {
            label: "pet".to_string(),
            command,
            formats,
            capabilities: WorkerCapabilities {
                text_layer,
                render,
                ocr,
            },
            max_pages,
            timeout_ms,
        })
    }

    pub fn handles(&self, format: &str) -> bool {
        self.formats.iter().any(|name| name == format)
    }

    pub fn can_recognise(&self) -> bool {
        self.capabilities.ocr && self.capabilities.render
    }
}

/// The formats a declaration may name: the two long-parse readers this crate owns.
pub const ROUTED_FORMATS: [&str; 2] = ["pdf", "docx"];

fn parse_argv(section: Option<&Value>) -> Result<Vec<String>, String> {
    let Some(value) = section else {
        return Err(
            "documentWorker names no command; there is nothing to run (the command is argv, one \
             element per argument)"
                .to_string(),
        );
    };
    let Some(items) = value.as_array() else {
        return Err(format!(
            "documentWorker.command must be an array of strings (argv); got {value}. There is no \
             shell in between, so nothing is re-split or expanded"
        ));
    };
    if items.is_empty() {
        return Err("documentWorker.command is empty; there is nothing to run".to_string());
    }
    let mut argv = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let Some(text) = item.as_str().map(str::trim).filter(|text| !text.is_empty()) else {
            return Err(format!(
                "documentWorker.command[{index}] must be a non-empty string; an empty element is \
                 an argument nobody wrote"
            ));
        };
        argv.push(text.to_string());
    }
    Ok(argv)
}

fn flag(object: &serde_json::Map<String, Value>, key: &str, default: bool) -> Result<bool, String> {
    match object.get(key) {
        None | Some(Value::Null) => Ok(default),
        Some(Value::Bool(value)) => Ok(*value),
        Some(other) => Err(format!(
            "documentWorker.{key} must be true or false; got {other}"
        )),
    }
}

/// One call's worth of work: which pages, of which bytes, with which budgets.
#[derive(Clone, Debug)]
pub struct DocumentRequest {
    pub operation: String,
    pub path: String,
    pub sha256: String,
    /// 1-based page numbers. Empty means "the worker decides" (the whole document).
    pub pages: Vec<u64>,
    /// `auto` / `off` / `force`: whether a page without a text layer is rendered and recognised.
    pub ocr: String,
    pub dpi: u32,
    pub max_pixels_per_page: u64,
}

impl DocumentRequest {
    pub fn to_json(&self, request_id: &str, worker: &DocumentWorker) -> Value {
        json!({
            "version": DOC_WORKER_PROTOCOL,
            "type": "request",
            "requestId": request_id,
            "operation": self.operation,
            "input": {"path": self.path, "sha256": self.sha256},
            "pages": self.pages,
            "ocr": self.ocr,
            "limits": {
                "deadlineMs": worker.timeout_ms,
                "dpi": self.dpi,
                "maxPixelsPerPage": self.max_pixels_per_page,
                "maxPagesPerBatch": worker.max_pages,
                "maxOutputBytes": DOC_WORKER_REPLY_LIMIT_BYTES,
            },
        })
    }
}

/// One page's answer, with everything a delivered number needs to be traced back.
#[derive(Clone, Debug)]
pub struct PageEvidence {
    pub page: u64,
    /// One of [`BASES`]; anything else is refused by `parse_page`.
    pub basis: String,
    pub text: String,
    /// Recognised text blocks, in the worker's reading order (`{text, score, box}`).
    pub blocks: Vec<Value>,
    /// The digest of the rendered image the text was recognised from.
    pub render_sha256: Option<String>,
    /// The OCR model's own digest, so a later model change is visible.
    pub ocr_model_digest: Option<String>,
    /// Why this page is `unreadable`, when it is.
    pub reason: Option<String>,
    pub width: Option<u64>,
    pub height: Option<u64>,
}

/// A completed reply.
#[derive(Clone, Debug)]
pub struct DocumentReply {
    pub status: String,
    pub pages: Vec<PageEvidence>,
    pub worker_version: String,
    pub capabilities: WorkerCapabilities,
    pub next_page: Option<u64>,
    pub elapsed_ms: u64,
    pub process_exit: Option<i32>,
    /// The `progress` lines the helper emitted before answering, in order.
    pub progress: Vec<Value>,
    /// What the worker says about the *document* as a whole: `{format, structured, paragraphs,
    /// tables}`. Required for a `.docx` (a worker that cannot count paragraphs and tables is not
    /// reading the same document this crate reads), absent for a PDF.
    pub document: Option<Value>,
}

impl DocumentReply {
    /// The pages' text in page order.
    ///
    /// Joined with a blank line rather than a page marker: the report carries `pageStarts`, so a
    /// character offset in this text maps to a page without the model having to parse a marker
    /// out of the text itself.
    pub fn text(&self) -> String {
        self.pages
            .iter()
            .map(|page| page.text.trim_end())
            .collect::<Vec<_>>()
            .join("\n\n")
    }

    /// Where each page's text begins, in the composed [`DocumentReply::text`].
    pub fn page_starts(&self) -> Vec<(u64, usize)> {
        let mut starts = Vec::with_capacity(self.pages.len());
        let mut at = 0usize;
        for page in &self.pages {
            starts.push((page.page, at));
            at += page.text.trim_end().chars().count() + 2;
        }
        starts
    }

    pub fn recognised_pages(&self) -> usize {
        self.pages
            .iter()
            .filter(|page| page.basis == "ocr_text")
            .count()
    }

    pub fn unreadable_pages(&self) -> usize {
        self.pages
            .iter()
            .filter(|page| page.basis == "unreadable")
            .count()
    }
}

/// A call that produced no reply at all.
#[derive(Clone, Debug)]
pub struct DocWorkerFailure {
    pub class: ErrorClass,
    pub reason: String,
    /// Whether the helper was started at all. A declaration that never ran is a *declaration*
    /// problem (the caller may fall back); one that ran and failed is a *worker* problem.
    pub started: bool,
}

impl DocWorkerFailure {
    fn external(reason: impl Into<String>) -> DocWorkerFailure {
        DocWorkerFailure {
            class: ErrorClass::ExternalError,
            reason: reason.into(),
            started: true,
        }
    }

    fn not_started(reason: impl Into<String>) -> DocWorkerFailure {
        DocWorkerFailure {
            class: ErrorClass::ExternalError,
            reason: reason.into(),
            started: false,
        }
    }

    fn timed_out(reason: impl Into<String>) -> DocWorkerFailure {
        DocWorkerFailure {
            class: ErrorClass::Timeout,
            reason: reason.into(),
            started: true,
        }
    }

    fn cancelled(reason: impl Into<String>) -> DocWorkerFailure {
        DocWorkerFailure {
            class: ErrorClass::Cancelled,
            reason: reason.into(),
            started: true,
        }
    }
}

/// Runs one request against one declared worker.
///
/// Blocking on purpose, like the host bridge: one short-lived process per call, and the caller
/// is a tool `execute` that already owns a cancel token. Doing it on a tokio worker would only
/// add a thread that cannot kill a child tree.
///
/// The worker's `timeout_ms` is an inactivity window: every progress frame or new stdout byte
/// resets it, so a long parse that keeps reporting progress is never stopped for spending time.
/// The call ends only when the helper answers, exits, is cancelled, or goes quiet past the idle
/// window. A caller with an absolute bound uses [`call_with_deadline`].
pub fn call(
    worker: &DocumentWorker,
    request: &DocumentRequest,
    cancel: &CancelToken,
) -> Result<DocumentReply, DocWorkerFailure> {
    call_with_deadline(worker, request, cancel, None)
}

/// [`call`] with an optional absolute deadline for the whole worker run.
pub fn call_with_deadline(
    worker: &DocumentWorker,
    request: &DocumentRequest,
    cancel: &CancelToken,
    explicit_deadline: Option<Duration>,
) -> Result<DocumentReply, DocWorkerFailure> {
    if cancel.is_cancelled() {
        return Err(DocWorkerFailure::cancelled(
            "the turn was cancelled before the document worker was started",
        ));
    }
    if worker.command.is_empty() {
        return Err(DocWorkerFailure::not_started(
            "the document worker declaration has an empty command; there is nothing to run",
        ));
    }
    let request_id = request_id(&request.path, &request.sha256, &request.pages);
    let body = request.to_json(&request_id, worker);
    let line = serde_json::to_vec(&body).unwrap_or_default();
    if line.len() > DOC_WORKER_REQUEST_LIMIT_BYTES {
        return Err(DocWorkerFailure::not_started(format!(
            "the document request is {} bytes, over the {DOC_WORKER_REQUEST_LIMIT_BYTES}-byte \
             protocol limit; it cannot be sent",
            line.len()
        )));
    }
    let explicit_at = match explicit_deadline {
        Some(deadline) => Some(explicit_deadline_at(deadline)?),
        None => None,
    };
    let mut session = WorkerSession::open(worker)?;
    match session.request(worker, request, cancel, explicit_at) {
        Ok(mut reply) => {
            let exit = session.finish();
            reply.process_exit = exit.or(Some(0));
            Ok(reply)
        }
        Err(failure) => {
            session.stop();
            Err(failure)
        }
    }
}

/// Converts a caller's deadline into an `Instant` without panicking on overflow, and refuses
/// values outside the declared `timeoutMs` range before anything is spawned.
fn explicit_deadline_at(deadline: Duration) -> Result<Instant, DocWorkerFailure> {
    let limit = Duration::from_millis(DOC_WORKER_MAX_TIMEOUT_MS);
    let at = if deadline > limit {
        None
    } else {
        Instant::now().checked_add(deadline)
    };
    at.ok_or_else(|| DocWorkerFailure {
        class: ErrorClass::InvalidInput,
        reason: format!(
            "doc.read: the explicit deadline timeoutMs={} is outside 1..={} ms or cannot be \
             represented on this system's clock; no worker was started",
            deadline.as_millis(),
            DOC_WORKER_MAX_TIMEOUT_MS
        ),
        started: false,
    })
}

/// One live worker process kept across the batches of a single read.
///
/// The helper protocol is line-delimited (`serve_stdio` reads one request per line), so a
/// paged read sends every batch as another request line to the same process instead of
/// spawning and parsing the document again for each batch. Closing stdin and reaping (or
/// stopping on a timeout) happens exactly once when the session ends.
pub(crate) struct WorkerSession {
    wire: ChildWire,
    closed: bool,
}

impl WorkerSession {
    pub(crate) fn open(worker: &DocumentWorker) -> Result<WorkerSession, DocWorkerFailure> {
        if worker.command.is_empty() {
            return Err(DocWorkerFailure::not_started(
                "the document worker declaration has an empty command; there is nothing to run",
            ));
        }
        match ChildWire::open(
            &worker.command,
            None,
            &[],
            DOC_WORKER_REPLY_LIMIT_BYTES,
            DOC_WORKER_STDERR_LIMIT_BYTES,
            DOC_WORKER_REQUEST_LIMIT_BYTES,
        ) {
            Ok(wire) => Ok(WorkerSession {
                wire,
                closed: false,
            }),
            Err(fault) => Err(if fault.started {
                DocWorkerFailure {
                    class: ErrorClass::InternalError,
                    reason: fault.reason,
                    started: true,
                }
            } else {
                DocWorkerFailure::not_started(format!(
                    "the document worker could not be started: {}",
                    fault.reason
                ))
            }),
        }
    }

    pub(crate) fn request(
        &mut self,
        worker: &DocumentWorker,
        request: &DocumentRequest,
        cancel: &CancelToken,
        explicit_at: Option<Instant>,
    ) -> Result<DocumentReply, DocWorkerFailure> {
        if cancel.is_cancelled() {
            self.stop();
            return Err(DocWorkerFailure::cancelled(
                "the turn was cancelled while the document worker was reading; the worker \
                 and everything it started were stopped, and no text is reported.",
            ));
        }
        let request_id = request_id(&request.path, &request.sha256, &request.pages);
        let body = request.to_json(&request_id, worker);
        let line = serde_json::to_vec(&body).unwrap_or_default();
        if line.len() > DOC_WORKER_REQUEST_LIMIT_BYTES {
            self.stop();
            return Err(DocWorkerFailure {
                class: ErrorClass::InternalError,
                reason: format!(
                    "doc.read: the document request is {} bytes, over the \
                     {DOC_WORKER_REQUEST_LIMIT_BYTES}-byte protocol limit; it cannot be sent",
                    line.len()
                ),
                started: true,
            });
        }
        let request_started = self.wire.age();
        // The request goes first: a helper that waits for a line before answering would otherwise
        // never answer. A bounded request means this write cannot fill the pipe and block, which is
        // what keeps it safe to write before reading. Stdin stays open between batches so the
        // same helper process answers the next request line.
        let wrote = self.wire.write_line(&line);
        let idle = Duration::from_millis(worker.timeout_ms);
        let mut progress: Vec<Value> = Vec::new();
        let mut reply_line: Option<Vec<u8>> = None;
        let mut interrupted = wrote.err();

        while interrupted.is_none() && reply_line.is_none() {
            match self.wire.read_frame_with_idle(idle, explicit_at, cancel) {
                Ok(Some(frame)) => {
                    if frame.is_empty() {
                        // An empty line is not a frame; it is not an error either.
                        continue;
                    }
                    let Ok(value) = serde_json::from_slice::<Value>(&frame) else {
                        progress.push(json!({"unreadableFrame": true}));
                        continue;
                    };
                    match value.get("type").and_then(Value::as_str) {
                        Some("reply") => reply_line = Some(frame),
                        _ => progress.push(value),
                    }
                }
                Ok(None) => break,
                Err(fault) => interrupted = Some(fault),
            }
        }

        if !(reply_line.is_some() && interrupted.is_none()) {
            self.stop();
        }
        let elapsed_ms = self.wire.age().saturating_sub(request_started).as_millis() as u64;
        let exit_code = self.wire.exit_code();
        let stderr = self.wire.stderr_tail_text(600);

        if let Some(fault) = interrupted {
            let detail = if stderr.is_empty() {
                String::new()
            } else {
                format!(" Its own last words: {stderr}")
            };
            return Err(match fault {
                WireFault::Cancelled(_) => DocWorkerFailure::cancelled(format!(
                    "doc.read: the turn was cancelled while the document worker was reading; the \
                     worker and everything it started were stopped, and no text is reported.\
                     {detail}"
                )),
                WireFault::Timeout(reason) => DocWorkerFailure::timed_out(format!(
                    "doc.read: the document worker: {reason} ({elapsed_ms} ms elapsed).{detail}"
                )),
                WireFault::Write(reason) | WireFault::Closed(reason) => DocWorkerFailure {
                    class: ErrorClass::InternalError,
                    reason: format!(
                        "doc.read: the document worker could not be spoken to: {reason}.{detail}"
                    ),
                    started: true,
                },
            });
        }

        let Some(line) = reply_line else {
            let said = if stderr.is_empty() {
                "It wrote nothing to stderr.".to_string()
            } else {
                format!("Its own last words: {stderr}")
            };
            return Err(DocWorkerFailure::external(format!(
                "doc.read: the document worker exited with {}{} and answered no reply. {said}{}",
                exit_code
                    .map(|code| code.to_string())
                    .unwrap_or_else(|| "<no exit code>".to_string()),
                if self.wire.tree_unavailable().is_some() {
                    " (its process tree could not be enumerated on this platform)"
                } else {
                    ""
                },
                if self.wire.stdout_bytes().is_empty() {
                    ""
                } else {
                    " (it did write something to stdout, but not a protocol reply)"
                }
            )));
        };
        let mut reply = parse_reply(&line, elapsed_ms)?;
        reply.process_exit = None;
        reply.progress = progress;
        Ok(reply)
    }

    /// Closes the helper's stdin so it exits on its own and reaps it. The exit code stays the
    /// helper's own fact rather than a record of having been killed.
    pub(crate) fn finish(&mut self) -> Option<i32> {
        if self.closed {
            return self.wire.exit_code();
        }
        self.wire.close_stdin();
        self.wire.finish();
        self.closed = true;
        self.wire.exit_code()
    }

    /// Stops the whole tree and drains both pipes. Repeated calls are harmless.
    pub(crate) fn stop(&mut self) -> Option<i32> {
        if !self.closed {
            self.wire.stop();
            self.closed = true;
        }
        self.wire.exit_code()
    }
}

impl Drop for WorkerSession {
    fn drop(&mut self) {
        if !self.closed {
            self.wire.stop();
        }
    }
}

fn parse_reply(line: &[u8], elapsed_ms: u64) -> Result<DocumentReply, DocWorkerFailure> {
    let value: Value = serde_json::from_slice(line).map_err(|error| {
        DocWorkerFailure::external(format!(
            "doc.read: the document worker answered something that is not JSON ({error})"
        ))
    })?;
    let version = value
        .get("version")
        .and_then(Value::as_u64)
        .unwrap_or_default();
    if version != DOC_WORKER_PROTOCOL {
        return Err(DocWorkerFailure::external(format!(
            "doc.read: the document worker speaks protocol {version}, and this build speaks \
             {DOC_WORKER_PROTOCOL}. Nothing is guessed across a version boundary"
        )));
    }
    let status = value
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !matches!(status.as_str(), "ok" | "partial" | "failed") {
        return Err(DocWorkerFailure::external(format!(
            "doc.read: the document worker answered the status {status:?}, which this build does \
             not know (ok / partial / failed)"
        )));
    }
    let capabilities = value.get("capabilities").cloned().unwrap_or(Value::Null);
    let capabilities = WorkerCapabilities {
        text_layer: capabilities
            .get("textLayer")
            .and_then(Value::as_bool)
            .unwrap_or(true),
        render: capabilities
            .get("render")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        ocr: capabilities
            .get("ocr")
            .and_then(Value::as_bool)
            .unwrap_or(false),
    };
    let mut pages = Vec::new();
    for item in value
        .get("pages")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        pages.push(parse_page(&item)?);
    }
    if status == "failed" && pages.is_empty() {
        let reason = value
            .get("reason")
            .and_then(Value::as_str)
            .unwrap_or("the worker gave no reason")
            .to_string();
        return Err(DocWorkerFailure::external(format!(
            "doc.read: the document worker could not read this file: {reason}"
        )));
    }
    Ok(DocumentReply {
        status,
        pages,
        worker_version: value
            .get("workerVersion")
            .and_then(Value::as_str)
            .unwrap_or("unknown")
            .to_string(),
        capabilities,
        next_page: value.get("nextPage").and_then(Value::as_u64),
        elapsed_ms: value
            .get("elapsedMs")
            .and_then(Value::as_u64)
            .unwrap_or(elapsed_ms),
        process_exit: None,
        progress: Vec::new(),
        document: value.get("document").cloned().filter(|doc| doc.is_object()),
    })
}

fn parse_page(item: &Value) -> Result<PageEvidence, DocWorkerFailure> {
    let page = item.get("page").and_then(Value::as_u64).unwrap_or_default();
    if page == 0 {
        return Err(DocWorkerFailure::external(
            "doc.read: the document worker answered a page with no 1-based number; a page nobody \
             can point at is not evidence",
        ));
    }
    let basis = item
        .get("basis")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !BASES.contains(&basis.as_str()) {
        return Err(DocWorkerFailure::external(format!(
            "doc.read: page {page} came back with the basis {basis:?}, which is not one of the \
             closed set ({})",
            BASES.join(" / ")
        )));
    }
    let text = item
        .get("text")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let blocks = item
        .get("blocks")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    if basis == "ocr_text" && text.trim().is_empty() {
        return Err(DocWorkerFailure::external(format!(
            "doc.read: page {page} claims OCR text and delivered none. An empty recognition is \
             not a recognised page"
        )));
    }
    // Recognised text without the image it came from cannot be traced: refuse rather than
    // deliver a number nobody can check.
    let render_sha256 = item
        .get("renderSha256")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|digest| !digest.is_empty())
        .map(str::to_string);
    if basis == "ocr_text" && render_sha256.is_none() {
        return Err(DocWorkerFailure::external(format!(
            "doc.read: page {page} was recognised but names no rendered image; without it the \
             text cannot be traced back to a page"
        )));
    }
    Ok(PageEvidence {
        page,
        basis,
        text,
        blocks,
        render_sha256,
        ocr_model_digest: item
            .get("ocrModelDigest")
            .and_then(Value::as_str)
            .map(str::to_string),
        reason: item
            .get("reason")
            .and_then(Value::as_str)
            .map(str::to_string),
        width: item.get("width").and_then(Value::as_u64),
        height: item.get("height").and_then(Value::as_u64),
    })
}

/// One request id: the helper echoes it, so a reply cannot be paired with the wrong request if
/// this ever grows to more than one call per worker.
fn request_id(path: &str, sha256: &str, pages: &[u64]) -> String {
    let digest = pet_kernel::canonical::sha256_digest(
        format!("{path}\u{1f}{sha256}\u{1f}{pages:?}").as_bytes(),
    );
    format!("doc:{}", &digest[..16])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_page_without_a_number_is_not_evidence() {
        let refused = parse_page(&json!({"basis": "text_layer", "text": "x"})).unwrap_err();
        assert!(refused.reason.contains("1-based"), "{}", refused.reason);
    }

    #[test]
    fn the_basis_set_is_closed() {
        let refused = parse_page(&json!({"page": 1, "basis": "guess", "text": "x"})).unwrap_err();
        assert!(refused.reason.contains("closed set"), "{}", refused.reason);
    }

    #[test]
    fn recognised_text_must_name_the_image_it_came_from() {
        let refused =
            parse_page(&json!({"page": 2, "basis": "ocr_text", "text": "87.65"})).unwrap_err();
        assert!(refused.reason.contains("trace"), "{}", refused.reason);
        let accepted = parse_page(&json!({
            "page": 2,
            "basis": "ocr_text",
            "text": "87.65",
            "renderSha256": "aa",
        }))
        .expect("with a digest this is evidence");
        assert_eq!(accepted.render_sha256.as_deref(), Some("aa"));
    }

    #[test]
    fn an_empty_recognition_is_not_a_recognised_page() {
        let refused = parse_page(&json!({
            "page": 3,
            "basis": "ocr_text",
            "text": "  ",
            "renderSha256": "aa",
        }))
        .unwrap_err();
        assert!(
            refused.reason.contains("empty recognition"),
            "{}",
            refused.reason
        );
    }
}
