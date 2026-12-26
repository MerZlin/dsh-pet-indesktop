//! `pet-harness document-worker`: this build's own document backend, in its own process.
//!
//! `H0-FIX-W5A-2026-11-15.md` §④ recorded why the PDF parse stayed in-process: a killable worker
//! needs a binary that ships with the product, and inventing one "only findable in the dev tree"
//! would be the same fake isolation in a new shape. That objection is answered by putting the
//! worker **in the binary that already ships**: this subcommand. `serve` and `run` declare it as
//! their document backend, so a deployment with no product host still reads long documents
//! outside the process that owns the store, the turn and the cancellation.
//!
//! What this worker can and cannot do is declared, not implied:
//!
//! * `textLayer: true` — the same `pdf_extract` / OOXML readers `doc.read` has always used
//!   (`pet_tools::read_document`, one implementation for both callers).
//! * `render: false`, `ocr: false` — there is no renderer here. A scanned page comes back with
//!   basis `empty_page` and a reason, never with guessed text. The product's Python worker
//!   (QtPdf + RapidOCR) is the backend that declares those two; the tool prefers whichever the
//!   host declares first, and the answer says which one ran.
//!
//! Wire format: one JSON request line in, one `type:"reply"` line out, diagnostics on stderr —
//! the protocol in `pet_tools::doc_worker`. The request names the file and the digest the caller
//! observed; the worker re-computes it and refuses a mismatch, because a page's evidence is only
//! evidence for the bytes it was read from.
//!
//! Why a subcommand of this same binary and not a crate: `verify-artifacts` already is one, for
//! the same reason — a second binary is a second thing to package, sign, and forget to ship.

use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_tools::doc_worker::{DOC_WORKER_MAX_PAGES_PER_BATCH, DOC_WORKER_PROTOCOL};

/// The subcommand name, as `pet-harness help` prints it and `serve` declares it.
pub const COMMAND: &str = "document-worker";

/// The inactivity window the self-declared worker asks for. The window resets on every
/// progress frame or new stdout byte, so a text-layer parse of the 64 MiB ceiling (measured
/// ~58 s on this machine, `evidence/45/w5a/b07-pdf-parse-measurement.txt`, extrapolated) is
/// not stopped for spending time; only a silent worker is stopped.
pub const SELF_TIMEOUT_MS: u64 = 120_000;

/// The declaration `serve`/`run` append when the host declared no document worker of its own.
///
/// Value, not text: the caller merges it into whatever the product wrote, so both backends
/// travel in the one channel that already exists (`PET_HARNESS_HOST_TOOLS`).
pub fn self_declaration(exe: &Path) -> Value {
    json!({
        "command": [exe.display().to_string(), COMMAND, ARG_STDIO],
        "formats": ["pdf", "docx"],
        "textLayer": true,
        "render": false,
        "ocr": false,
        "maxPages": DOC_WORKER_MAX_PAGES_PER_BATCH,
        "timeoutMs": SELF_TIMEOUT_MS,
    })
}

/// The argv suffix that makes this binary the worker.
pub const ARG_STDIO: &str = "--stdio";

/// Appends this build's worker to the host's declaration text.
///
/// Returns `None` when there is nothing to say (the platform cannot name this executable), so a
/// deployment whose `current_exe` is unavailable keeps exactly the behaviour it had. The host's
/// own worker stays **first** in the list: its QtPdf/RapidOCR backend can do more, and the tool
/// takes the first worker that claims the format.
pub fn declare_self(raw: Option<&str>) -> Option<String> {
    let exe = std::env::current_exe().ok()?;
    let mut declaration: Value = match raw.map(str::trim).filter(|text| !text.is_empty()) {
        Some(text) => match serde_json::from_str(text) {
            Ok(value) => value,
            // Unreadable text is not this function's business: `HostTools::parse` already
            // reports it, and inventing a declaration here would hide that report.
            Err(_) => return raw.map(str::to_string),
        },
        None => json!({}),
    };
    let Some(object) = declaration.as_object_mut() else {
        return raw.map(str::to_string);
    };
    let mut workers: Vec<Value> = match object.get("documentWorker") {
        Some(Value::Array(items)) => items.clone(),
        Some(value @ Value::Object(_)) => vec![value.clone()],
        _ => Vec::new(),
    };
    let own = self_declaration(&exe);
    if workers.iter().any(|worker| worker == &own) {
        return Some(declaration.to_string());
    }
    workers.push(own);
    object.insert("documentWorker".to_string(), Value::Array(workers));
    Some(declaration.to_string())
}

/// One request → one reply. Never panics: a worker that dies leaves the caller with a timeout
/// instead of a diagnosis, and the diagnosis is the whole reason this path is typed.
pub fn handle(line: &str) -> Value {
    let request: Value = match serde_json::from_str(line) {
        Ok(value) => value,
        Err(error) => return failed(None, format!("the request is not JSON ({error})")),
    };
    let request_id = request
        .get("requestId")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let version = request
        .get("version")
        .and_then(Value::as_u64)
        .unwrap_or_default();
    if version != DOC_WORKER_PROTOCOL {
        return failed(
            Some(&request_id),
            format!("protocol {version} is not the one this worker speaks ({DOC_WORKER_PROTOCOL})"),
        );
    }
    let operation = request
        .get("operation")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    if !matches!(operation.as_str(), "read_pages" | "inspect") {
        return failed(
            Some(&request_id),
            format!(
                "the operation {operation:?} is not one this worker serves (read_pages, inspect); \
                 it has no renderer and no OCR, so render_pages is not offered either"
            ),
        );
    }
    let path = request
        .get("input")
        .and_then(|input| input.get("path"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if path.is_empty() {
        return failed(
            Some(&request_id),
            "the request names no input path".to_string(),
        );
    }
    let declared_sha = request
        .get("input")
        .and_then(|input| input.get("sha256"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let bytes = match std::fs::read(PathBuf::from(&path)) {
        Ok(bytes) => bytes,
        Err(error) => {
            return failed(
                Some(&request_id),
                format!("{path} could not be read: {error}"),
            );
        }
    };
    let actual_sha = pet_kernel::canonical::sha256_digest(&bytes);
    if !declared_sha.is_empty() && declared_sha != actual_sha {
        return failed(
            Some(&request_id),
            format!(
                "the bytes at {path} are not the ones the caller prepared (expected \
                 {declared_sha}, read {actual_sha}). Nothing is read from a file that changed \
                 under the call"
            ),
        );
    }
    let format = match format_of(&path) {
        Some(format) => format,
        None => return failed(Some(&request_id), format!("{path} is not a pdf or a .docx")),
    };
    let document = match pet_tools::read_document(&bytes, format) {
        Ok(document) => document,
        Err(reason) => return failed(Some(&request_id), reason),
    };
    let asked: Vec<u64> = request
        .get("pages")
        .and_then(Value::as_array)
        .map(|items| items.iter().filter_map(Value::as_u64).collect())
        .unwrap_or_default();
    let batch_limit = request
        .get("limits")
        .and_then(|limits| limits.get("maxPagesPerBatch"))
        .and_then(Value::as_u64)
        .map(|value| value.clamp(1, DOC_WORKER_MAX_PAGES_PER_BATCH as u64) as usize)
        .unwrap_or(5);
    let total = document.pages.len() as u64;
    let selected: Vec<u64> = if asked.is_empty() {
        (1..=total.min(batch_limit as u64)).collect()
    } else {
        asked
            .into_iter()
            .filter(|page| *page >= 1 && *page <= total)
            .collect()
    };
    let mut pages = Vec::with_capacity(selected.len());
    let mut empty_pages = 0usize;
    for page in &selected {
        let text = document
            .pages
            .get((*page - 1) as usize)
            .cloned()
            .unwrap_or_default();
        let trimmed = text.trim();
        if trimmed.is_empty() {
            empty_pages += 1;
        }
        pages.push(json!({
            "page": page,
            "basis": if trimmed.is_empty() { "empty_page" } else { "text_layer" },
            "text": text,
            // No renderer here: there is no image to name, and saying so is what stops a
            // caller from reading `pages` as recognised text.
            "renderSha256": Value::Null,
            "width": Value::Null,
            "height": Value::Null,
            "reason": if trimmed.is_empty() {
                Some("this page's text layer is empty. This worker has no page renderer and no \
                      OCR, so a scanned page's content is not reachable through it — the answer \
                      says `empty_page`, not `empty document`")
            } else {
                None
            },
        }));
    }
    let next_page = selected
        .last()
        .copied()
        .map(|last| last + 1)
        .filter(|next| *next <= total);
    json!({
        "version": DOC_WORKER_PROTOCOL,
        "type": "reply",
        "requestId": request_id,
        "status": if empty_pages == pages.len() && !pages.is_empty() { "partial" } else { "ok" },
        "workerVersion": format!("pet-harness/{}", env!("CARGO_PKG_VERSION")),
        "capabilities": {"textLayer": true, "render": false, "ocr": false},
        "document": {
            "format": document.format,
            "structured": document.structured,
            "paragraphs": document.paragraphs,
            "tables": document.tables,
        },
        "pages": pages,
        "pageCount": total,
        "nextPage": next_page,
    })
}

fn failed(request_id: Option<&str>, reason: String) -> Value {
    json!({
        "version": DOC_WORKER_PROTOCOL,
        "type": "reply",
        "requestId": request_id,
        "status": "failed",
        "workerVersion": format!("pet-harness/{}", env!("CARGO_PKG_VERSION")),
        "capabilities": {"textLayer": true, "render": false, "ocr": false},
        "pages": [],
        "reason": reason,
    })
}

fn format_of(path: &str) -> Option<&'static str> {
    let lower = path.to_ascii_lowercase();
    if lower.ends_with(".pdf") {
        Some("pdf")
    } else if lower.ends_with(".docx") {
        Some("docx")
    } else {
        None
    }
}

/// The subcommand's entry point: one request per line, one reply per line, diagnostics on
/// stderr so a caller that reads stdout as protocol never has to skip a log line.
pub fn serve_stdio() -> i32 {
    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    for line in stdin.lock().lines() {
        let line = match line {
            Ok(line) => line,
            Err(error) => {
                eprintln!("document-worker: reading the request failed: {error}");
                return 2;
            }
        };
        if line.trim().is_empty() {
            continue;
        }
        let reply = handle(&line);
        if serde_json::to_writer(&mut out, &reply).is_err() {
            return 2;
        }
        if out.write_all(b"\n").is_err() || out.flush().is_err() {
            // The caller stopped reading (cancelled or timed out): nothing left to say.
            return 0;
        }
        if reply.get("status").and_then(Value::as_str) == Some("failed") {
            return 1;
        }
    }
    0
}
