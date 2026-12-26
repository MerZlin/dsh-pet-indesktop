//! W14-D3: the long document parse leaves this process, and the answer says where it ran.
//!
//! `H0-FIX-W5A-2026-11-15.md` §④ recorded B07 as a **decision not to fix**: the PDF parse ran
//! on `spawn_blocking` behind a 64 MiB ceiling and `catch_unwind`, and neither can stop work
//! that has already started. That record also said what would end it — a killable worker
//! process — and `docs/plans/HARNESS-V2-CAPABILITY-PLAN-2026-11-15.md` §D3 specified it. This
//! file is the gate for that change:
//!
//! * **A declared worker really runs.** The tool spawns the declared command, speaks the
//!   document protocol with it, and reports `worker.backend`/`worker.pages` — so "which code
//!   read this file" is an answer field, not a guess.
//! * **A worker that does not answer is killed, not abandoned.** A declaration whose helper
//!   sleeps past its deadline leaves **no** work behind: the tool returns a timeout, and the
//!   helper's own "I finished" marker never appears.
//! * **A broken declaration degrades out loud.** An unreadable command must not silently
//!   remove the capability: the read still happens (in-process, as before) and the answer
//!   carries the reason the worker was not used.
//! * **Cancellation reaches the tree before the tool reports.** A cancelled turn must not
//!   leave a helper parsing in the background.
//! * **Capabilities are what the declaration says, not what we wish.** A worker that declares
//!   no renderer/OCR produces an answer whose `ocr.available` is false with that reason.
//!
//! The fake helper is a `.cmd` that echoes a canned protocol line (or dumps a marker), so the
//! process boundary under test is a real one on this platform. The product's real worker
//! (QtPdf render + RapidOCR) is exercised on the Python side.

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::ToolContext;
use pet_kernel::CancelToken;
use pet_tools::doc_worker::{DocumentRequest, DocumentWorker, DOC_WORKER_PROTOCOL};
use pet_tools::host::HostTools;
use pet_tools::HostWiring;

// ---------------------------------------------------------------- helpers

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w14-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime")
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:w14",
        )
        .with_turn("turn:w14")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn run_with(
    runtime: &tokio::runtime::Runtime,
    root: &Path,
    args: Value,
    wiring: HostWiring,
    cancel: CancelToken,
) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root, "operation:w14");
    let tool = pet_tools::registry_with_host(root, wiring)
        .get("doc.read")
        .expect("doc.read is registered");
    let prepared = tool.prepare(&args, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, cancel))
}

fn run_pdf(
    runtime: &tokio::runtime::Runtime,
    root: &Path,
    path: &Path,
    wiring: HostWiring,
) -> pet_kernel::ports::ToolExecution {
    run_with(
        runtime,
        root,
        json!({"path": path.display().to_string()}),
        wiring,
        CancelToken::new(),
    )
}

fn output_json(execution: &pet_kernel::ports::ToolExecution) -> Value {
    execution
        .output
        .as_ref()
        .map(|bytes| serde_json::from_slice(bytes).unwrap_or(Value::Null))
        .unwrap_or(Value::Null)
}

#[cfg(windows)]
fn cmd_helper(dir: &Path, name: &str, body: &str) -> Vec<String> {
    let path = dir.join(format!("{name}.cmd"));
    std::fs::write(&path, format!("@echo off\r\n{body}\r\n")).expect("write helper");
    vec![
        "cmd".to_string(),
        "/c".to_string(),
        path.to_string_lossy().to_string(),
    ]
}

/// A declaration that names one helper command and nothing else the protocol needs to guess.
fn declaration(command: &[String], extra: Value) -> HostTools {
    let mut worker = json!({
        "command": command,
        "formats": ["pdf", "docx"],
        "timeoutMs": 8000,
    });
    if let (Some(object), Some(more)) = (worker.as_object_mut(), extra.as_object()) {
        for (key, value) in more {
            object.insert(key.clone(), value.clone());
        }
    }
    HostTools::parse(Some(&json!({ "documentWorker": worker }).to_string()))
}

fn page(page: u64, basis: &str, text: &str) -> Value {
    json!({
        "page": page,
        "basis": basis,
        "text": text,
        "renderSha256": format!("{:064x}", page),
        "blocks": [{"text": text, "score": 0.91, "box": [[1.0, 2.0], [3.0, 2.0], [3.0, 4.0], [1.0, 4.0]]}],
    })
}

/// A canned protocol reply: one page with a text layer, one scanned page that came back as OCR.
fn canned_scan_reply(request_id: &str) -> Value {
    json!({
        "version": DOC_WORKER_PROTOCOL,
        "type": "reply",
        "requestId": request_id,
        "status": "ok",
        "workerVersion": "fake-1",
        "capabilities": {"textLayer": true, "render": true, "ocr": true},
        "pages": [
            page(1, "text_layer", "Page one has a text layer: 2024-03-01 totals 1 234.56."),
            page(2, "ocr_text", "Scanned page two: invoice 9911 total 87.65 units."),
        ],
    })
}

/// A minimal one-page PDF; the fake worker never looks at it, but `doc.read` does.
fn synthetic_pdf() -> Vec<u8> {
    let content = "BT /F1 12 Tf 10 100 Td (page text 0123456789) Tj ET\n";
    let mut objects: Vec<String> = Vec::new();
    objects.push("<< /Type /Catalog /Pages 2 0 R >>".to_string());
    objects.push("<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string());
    objects.push(
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R \
         /Resources << /Font << /F1 5 0 R >> >> >>"
            .to_string(),
    );
    objects.push(format!(
        "<< /Length {} >>\nstream\n{content}endstream",
        content.len()
    ));
    objects.push("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_string());
    let mut pdf = String::from("%PDF-1.4\n");
    let mut offsets = Vec::new();
    for (index, body) in objects.iter().enumerate() {
        offsets.push(pdf.len());
        pdf.push_str(&format!("{} 0 obj\n{body}\nendobj\n", index + 1));
    }
    let xref_at = pdf.len();
    pdf.push_str(&format!("xref\n0 {}\n", objects.len() + 1));
    pdf.push_str("0000000000 65535 f \n");
    for offset in &offsets {
        pdf.push_str(&format!("{offset:010} 00000 n \n"));
    }
    pdf.push_str(&format!(
        "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n",
        objects.len() + 1
    ));
    pdf.into_bytes()
}

fn pdf_fixture(dir: &Path) -> PathBuf {
    let path = dir.join("scan.pdf");
    std::fs::write(&path, synthetic_pdf()).expect("write pdf");
    path
}

// ---------------------------------------------------------------- the cases

/// The parse really left this process, and the answer says which pages came from OCR.
#[cfg(windows)]
#[test]
fn a_declared_worker_reads_the_pdf_and_every_page_carries_its_own_evidence() {
    let dir = temp_dir("worker-pages");
    let path = pdf_fixture(&dir);
    let reply = canned_scan_reply("any");
    let line = reply.to_string();
    assert!(
        !line.contains('|') && !line.contains('<') && !line.contains('>') && !line.contains('%'),
        "the canned reply must not carry a cmd metacharacter: {line}"
    );
    let command = cmd_helper(&dir, "worker", &format!("echo {line}"));
    let runtime = runtime();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({}))),
    );

    assert_eq!(execution.outcome, Outcome::Succeeded, "{:?}", execution);
    let report = output_json(&execution);
    let worker = &report["worker"];
    assert_eq!(
        worker["backend"], "worker",
        "the answer must say the parse ran in a declared worker: {report}"
    );
    assert_eq!(worker["processExit"], 0, "{report}");
    let pages = report["pages"]
        .as_array()
        .unwrap_or_else(|| panic!("the answer carries one entry per page: {report}"));
    assert_eq!(pages.len(), 2, "{report}");
    assert_eq!(pages[0]["basis"], "text_layer", "{report}");
    assert_eq!(pages[1]["basis"], "ocr_text", "{report}");
    // Every number a scanned page delivered must be traceable: which page, which blocks, which
    // rendered image, and which source file.
    assert_eq!(
        pages[1]["renderSha256"],
        format!("{:064x}", 2u64),
        "an OCR page must name the image it was recognised from: {report}"
    );
    assert_eq!(
        pages[1]["blocks"][0]["text"], "Scanned page two: invoice 9911 total 87.65 units.",
        "{report}"
    );
    assert_eq!(
        report["sourceSha256"],
        pet_kernel::canonical::sha256_digest(&synthetic_pdf()),
        "the answer must name the source bytes it read: {report}"
    );
    assert!(
        report["text"]
            .as_str()
            .unwrap_or_default()
            .contains("87.65"),
        "both pages' text is delivered: {report}"
    );
    // OCR text is not native vision and not a table reading; the answer says so.
    assert_eq!(report["ocr"]["available"], true, "{report}");
    assert_eq!(report["ocr"]["pagesRecognised"], 1, "{report}");
    let _ = std::fs::remove_dir_all(&dir);
}

/// A helper that never answers is killed at the deadline: its own "finished" marker never lands.
#[cfg(windows)]
#[test]
fn a_worker_that_misses_its_deadline_is_killed_and_says_so() {
    let dir = temp_dir("worker-deadline");
    let path = pdf_fixture(&dir);
    let started = dir.join("started.txt");
    let finished = dir.join("finished.txt");
    let body = format!(
        "echo started> \"{}\"\r\nping -n 12 127.0.0.1 >nul\r\necho finished> \"{}\"",
        started.display(),
        finished.display()
    );
    let command = cmd_helper(&dir, "sleepy", &body);
    let runtime = runtime();
    let declaration = declaration(&command, json!({"timeoutMs": 400}));
    let began = Instant::now();
    let execution = run_pdf(&runtime, &dir, &path, HostWiring::declared(&declaration));
    let elapsed = began.elapsed();

    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "a worker that never answered must not be reported as a successful read: {:?}",
        execution
    );
    assert!(
        elapsed < Duration::from_secs(8),
        "the call returned after {elapsed:?}; the deadline was 400 ms — a bounded wait is the \
         whole point of a killable worker"
    );
    assert!(
        started.exists(),
        "the premise: the helper really ran (otherwise this proves nothing)"
    );
    std::thread::sleep(Duration::from_secs(3));
    assert!(
        !finished.exists(),
        "the helper outlived the call and finished its work anyway: that is the unkillable \
         `spawn_blocking` shape this lane exists to remove"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A declaration this build cannot run degrades out loud: the read still happens, and the
/// answer names the reason the worker was not used.
#[cfg(windows)]
#[test]
fn an_unrunnable_declaration_degrades_out_loud_instead_of_removing_the_capability() {
    let dir = temp_dir("worker-broken");
    let path = pdf_fixture(&dir);
    let command = vec![
        "definitely-not-a-program-here".to_string(),
        "--doc-worker".to_string(),
    ];
    let runtime = runtime();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({}))),
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "a worker that cannot start must not cost the user the read: {:?}",
        execution
    );
    let report = output_json(&execution);
    assert_eq!(
        report["worker"]["backend"], "in-process",
        "the answer must say the parse fell back into this process: {report}"
    );
    let problems = report["worker"]["problems"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(
        !problems.is_empty(),
        "falling back silently hides a broken declaration: {report}"
    );
    let said = problems
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join(" ");
    assert!(
        said.contains("definitely-not-a-program-here"),
        "the problem must name the command that could not be started: {said}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// Cancellation reaches the tree: a cancelled turn leaves no helper parsing in the background.
#[cfg(windows)]
#[test]
fn a_cancelled_call_kills_the_helper_with_the_turn() {
    let dir = temp_dir("worker-cancel");
    let path = pdf_fixture(&dir);
    let started = dir.join("started.txt");
    let finished = dir.join("finished.txt");
    let body = format!(
        "echo started> \"{}\"\r\nping -n 12 127.0.0.1 >nul\r\necho finished> \"{}\"",
        started.display(),
        finished.display()
    );
    let command = cmd_helper(&dir, "cancellable", &body);
    let cancel = CancelToken::new();
    let cancelled = cancel.clone();
    let flag = dir.join("cancelled.flag");
    let flag_path = flag.clone();
    std::thread::spawn(move || {
        while !started.exists() {
            std::thread::sleep(Duration::from_millis(20));
        }
        cancelled.cancel("w14", "test");
        let _ = std::fs::write(&flag_path, b"cancelled");
    });

    let runtime = runtime();
    let began = Instant::now();
    let execution = run_with(
        &runtime,
        &dir,
        json!({"path": path.display().to_string()}),
        HostWiring::declared(&declaration(&command, json!({"timeoutMs": 30_000}))),
        cancel,
    );
    let elapsed = began.elapsed();

    assert!(
        flag.exists(),
        "the premise: the cancel really happened mid-parse"
    );
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "a cancelled read is not a successful read: {:?}",
        execution
    );
    assert!(
        elapsed < Duration::from_secs(8),
        "cancellation took {elapsed:?}: the helper tree has to be stopped, not awaited"
    );
    std::thread::sleep(Duration::from_secs(3));
    assert!(
        !finished.exists(),
        "the helper finished its work after the turn was cancelled"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// What the worker can do is what the answer reports. A text-layer-only worker may not produce
/// an answer that claims OCR was available.
#[cfg(windows)]
#[test]
fn a_text_layer_only_worker_does_not_produce_an_ocr_claim() {
    let dir = temp_dir("worker-textlayer");
    let path = pdf_fixture(&dir);
    let reply = json!({
        "version": DOC_WORKER_PROTOCOL,
        "type": "reply",
        "requestId": "any",
        "status": "ok",
        "workerVersion": "fake-textlayer",
        "capabilities": {"textLayer": true, "render": false, "ocr": false},
        "pages": [page(1, "text_layer", "Only a text layer here.")],
    });
    let command = cmd_helper(&dir, "textonly", &format!("echo {}", reply));
    let runtime = runtime();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({}))),
    );

    assert_eq!(execution.outcome, Outcome::Succeeded, "{:?}", execution);
    let report = output_json(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert_eq!(
        report["ocr"]["available"], false,
        "a worker with no renderer and no OCR cannot make this true: {report}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A worker that keeps emitting progress frames is not stopped by its idle window: the window
/// resets on every frame, so the total run can exceed it many times over.
#[cfg(windows)]
#[test]
fn a_worker_that_keeps_sending_progress_is_not_stopped_by_the_idle_window() {
    let dir = temp_dir("worker-progress");
    let path = pdf_fixture(&dir);
    let reply = canned_scan_reply("any");
    let json_line = reply.to_string();
    let progress =
        json!({"version": DOC_WORKER_PROTOCOL, "type": "progress", "stage": "page", "done": 1});
    let body = format!(
        "echo {progress}\r\nping -n 2 127.0.0.1 >nul\r\necho {progress}\r\nping -n 2 127.0.0.1 >nul\r\necho {json_line}"
    );
    let command = cmd_helper(&dir, "progress", &body);
    let runtime = runtime();
    let began = Instant::now();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({"timeoutMs": 1_500}))),
    );
    let elapsed = began.elapsed();
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "progress frames must keep the worker alive across its idle window: {:?}",
        execution
    );
    assert!(
        elapsed > Duration::from_millis(1_500),
        "the premise: the worker ran longer than its 1.5 s idle window ({elapsed:?})"
    );
    let report = output_json(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert_eq!(
        report["pages"].as_array().map(Vec::len),
        Some(2),
        "{report}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// Output growth also resets the idle window: a partial line arriving in fragments keeps the
/// worker alive even before the line is complete.
#[cfg(windows)]
#[test]
fn a_worker_whose_output_keeps_growing_is_not_stopped_as_idle() {
    let dir = temp_dir("worker-growing-output");
    let path = pdf_fixture(&dir);
    let script = dir.join("growing_worker.py");
    let reply_path = dir.join("reply.json");
    std::fs::write(&reply_path, canned_scan_reply("any").to_string()).expect("write reply");
    std::fs::write(
        &script,
        r#"
import sys, time
sys.stdin.readline()
out = sys.stdout
for chunk in ['{"version":1,', '"type":"progress",', '"stage":"x"}']:
    out.write(chunk)
    out.flush()
    time.sleep(0.4)
out.write("\n")
out.flush()
time.sleep(0.4)
out.write(open(sys.argv[1], encoding="utf-8").read().strip() + "\n")
out.flush()
"#,
    )
    .expect("write growing worker");
    let command = vec![
        "python".to_string(),
        script.to_string_lossy().to_string(),
        reply_path.to_string_lossy().to_string(),
    ];
    let runtime = runtime();
    let began = Instant::now();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({"timeoutMs": 700}))),
    );
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "output growth must reset the idle window before a complete frame arrives: {:?}",
        execution
    );
    assert!(
        began.elapsed() > Duration::from_millis(700),
        "the premise: the run outlived the idle window ({:?})",
        began.elapsed()
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A caller-declared `timeoutMs` on `doc.read` is an absolute deadline even while the worker
/// keeps emitting progress frames.
#[cfg(windows)]
#[test]
fn a_doc_read_explicit_deadline_stops_a_progressing_worker() {
    let dir = temp_dir("worker-explicit-deadline");
    let path = pdf_fixture(&dir);
    let progress =
        json!({"version": DOC_WORKER_PROTOCOL, "type": "progress", "stage": "tick"}).to_string();
    let body = format!(":loop\r\necho {progress}\r\nping -n 2 127.0.0.1 >nul\r\ngoto loop");
    let command = cmd_helper(&dir, "looping", &body);
    let declaration = declaration(&command, json!({"timeoutMs": 8_000}));
    let runtime = runtime();
    let ctx = context(&dir, "operation:w14-explicit");
    let tool = pet_tools::registry_with_host(&dir, HostWiring::declared(&declaration))
        .get("doc.read")
        .expect("doc.read");
    let prepared = tool
        .prepare(
            &json!({"path": path.display().to_string(), "timeoutMs": 1_500}),
            &ctx,
        )
        .expect("prepare");
    let began = Instant::now();
    let execution = runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()));
    assert_ne!(execution.outcome, Outcome::Succeeded, "{:?}", execution);
    assert!(
        began.elapsed() < Duration::from_secs(6),
        "the explicit deadline must end the read, took {:?}",
        began.elapsed()
    );
    assert!(
        execution.summary.contains("explicit deadline"),
        "the failure must name the explicit deadline: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A silent worker is stopped after its idle window, and the reason says it stopped making
/// progress rather than only naming a generic timeout.
#[cfg(windows)]
#[test]
fn a_silent_worker_reports_the_idle_window_as_its_reason() {
    let dir = temp_dir("worker-idle-reason");
    let path = pdf_fixture(&dir);
    let body = "ping -n 12 127.0.0.1 >nul";
    let command = cmd_helper(&dir, "quiet", body);
    let runtime = runtime();
    let began = Instant::now();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({"timeoutMs": 500}))),
    );
    assert_ne!(execution.outcome, Outcome::Succeeded, "{:?}", execution);
    assert!(
        began.elapsed() < Duration::from_secs(6),
        "the idle window must bound the call, took {:?}",
        began.elapsed()
    );
    assert!(
        execution.summary.contains("no progress for 500 ms"),
        "the failure must name the idle window that fired: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A fake paged worker: it answers the first batch (no requested pages) with page 1 and
/// `nextPage: 2`, then answers the explicit batch starting at page 2. Each request's page list
/// is appended to a log file so the test can see the batching.
fn python_paged_worker(dir: &Path, mode: &str) -> (Vec<String>, PathBuf) {
    let script = dir.join("paged_worker.py");
    let log = dir.join("requests.log");
    std::fs::write(
        &script,
        r#"
import json, sys, time

log_path, mode = sys.argv[1], sys.argv[2]

def page(number, text):
    return {
        "page": number,
        "basis": "text_layer",
        "text": text,
        "renderSha256": None,
        "blocks": [],
    }

for line in sys.stdin:
    if not line.strip():
        continue
    request = json.loads(line)
    pages = request.get("pages") or []
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps(pages) + "\n")

    if mode == "stall_second" and pages:
        time.sleep(30)

    if not pages:
        reply = {
            "version": 1, "type": "reply", "status": "ok",
            "workerVersion": "fake-paged",
            "capabilities": {"textLayer": True, "render": False, "ocr": False},
            "pages": [page(1, "PAGE-ONE\n")],
            "nextPage": 2,
        }
    elif pages[0] == 2:
        reply = {
            "version": 1, "type": "reply", "status": "ok",
            "workerVersion": "fake-paged",
            "capabilities": {"textLayer": True, "render": False, "ocr": False},
            "pages": [page(2, "PAGE-TWO\n")],
            "nextPage": None,
        }
    else:
        reply = {
            "version": 1, "type": "reply", "status": "failed",
            "workerVersion": "fake-paged",
            "capabilities": {"textLayer": True, "render": False, "ocr": False},
            "pages": [], "reason": "unexpected pages list",
        }
    print(json.dumps(reply), flush=True)
"#,
    )
    .expect("write python worker");
    (
        vec![
            "python".to_string(),
            script.to_string_lossy().to_string(),
            log.to_string_lossy().to_string(),
            mode.to_string(),
        ],
        log,
    )
}

/// `doc.read` drives the worker in page batches (`nextPage` cursor + `maxPages`) and following
/// its own `nextStartChar` cursor across answers reconstructs the whole document.
#[cfg(windows)]
#[test]
fn doc_read_batches_a_paged_worker_and_follows_the_cursor_to_the_whole_document() {
    let dir = temp_dir("worker-batches");
    let path = pdf_fixture(&dir);
    let (command, log) = python_paged_worker(&dir, "batches");
    let attachment = declaration(&command, json!({"timeoutMs": 3_000, "maxPages": 5}));
    let runtime = runtime();
    let mut seen = String::new();
    let mut start = 0u64;
    for _ in 0..16 {
        let ctx = context(&dir, "operation:w14-batches");
        let tool = pet_tools::registry_with_host(&dir, HostWiring::declared(&attachment))
            .get("doc.read")
            .expect("doc.read");
        let prepared = tool
            .prepare(
                &json!({"path": path.display().to_string(), "startChar": start, "maxChars": 5}),
                &ctx,
            )
            .expect("prepare");
        let execution = runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()));
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = output_json(&execution);
        assert_eq!(report["worker"]["backend"], "worker", "{report}");
        assert_eq!(report["worker"]["partial"], false, "{report}");
        let text = report["text"].as_str().unwrap_or_default().to_string();
        seen.push_str(&text);
        if report["hasMore"] == json!(true) {
            start = report["nextStartChar"].as_u64().expect("nextStartChar");
        } else {
            break;
        }
    }
    assert_eq!(
        seen, "PAGE-ONE\n\nPAGE-TWO",
        "following the cursor covers the document"
    );
    let requests = std::fs::read_to_string(&log).expect("request log");
    let first: Vec<Value> = requests
        .lines()
        .take(2)
        .map(|line| serde_json::from_str(line).expect("page list"))
        .collect();
    assert_eq!(first[0], json!([]), "the first batch is worker-chosen");
    assert!(
        first[1]
            .as_array()
            .map(|pages| pages.first() == Some(&json!(2)))
            .unwrap_or(false),
        "the second batch starts at nextPage 2: {:?}",
        first[1]
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// When the worker goes quiet after at least one page has been accumulated, the read returns
/// the pages it got with `hasMore` and a cursor instead of failing the whole call.
#[cfg(windows)]
#[test]
fn an_idle_worker_after_pages_returns_the_pages_with_a_continuation_cursor() {
    let dir = temp_dir("worker-partial");
    let path = pdf_fixture(&dir);
    let (command, _log) = python_paged_worker(&dir, "stall_second");
    let runtime = runtime();
    let execution = run_pdf(
        &runtime,
        &dir,
        &path,
        HostWiring::declared(&declaration(&command, json!({"timeoutMs": 1_500}))),
    );
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "pages already received must not be lost to a later idle stop: {:?}",
        execution
    );
    let report = output_json(&execution);
    assert_eq!(report["text"], "PAGE-ONE", "{report}");
    assert_eq!(report["hasMore"], true, "{report}");
    assert_eq!(report["truncated"], true, "{report}");
    assert_eq!(
        report["nextStartChar"],
        json!("PAGE-ONE".chars().count()),
        "the cursor points at the end of the pages received: {report}"
    );
    assert_eq!(
        report["pages"].as_array().map(Vec::len),
        Some(1),
        "{report}"
    );
    assert_eq!(report["worker"]["partial"], true, "{report}");
    assert_eq!(report["worker"]["nextPage"], json!(2), "{report}");
    let reason = report["worker"]["partialReason"]
        .as_str()
        .unwrap_or_default();
    assert!(
        reason.contains("no progress for 1500 ms"),
        "the partial reason names the idle window: {reason}"
    );
    assert!(execution.execution_quiescent, "{execution:?}");
    let _ = std::fs::remove_dir_all(&dir);
}

/// The declaration parser: what a host may say, and what it may not.
#[test]
fn the_declaration_is_read_strictly() {
    let good = DocumentWorker::parse(&json!({
        "command": ["C:/py/python.exe", "-m", "pet.document_worker"],
        "formats": ["pdf"],
        "render": true,
        "ocr": true,
        "maxPages": 5,
        "timeoutMs": 120_000,
    }))
    .expect("a complete declaration");
    assert_eq!(good.command.len(), 3);
    assert!(good.capabilities.ocr);
    assert_eq!(good.max_pages, 5);

    // No command: nothing to run.
    assert!(DocumentWorker::parse(&json!({"formats": ["pdf"]})).is_err());
    // An empty argv element: the command is argv, not a string to re-split.
    assert!(DocumentWorker::parse(&json!({"command": ["python", ""]})).is_err());
    // A format this build does not route.
    assert!(
        DocumentWorker::parse(&json!({"command": ["python"], "formats": ["xlsx"]})).is_err(),
        "a declaration naming a format nothing routes must be refused, not silently kept"
    );
    // A deadline outside anything sane is a declaration this build cannot honour.
    assert!(DocumentWorker::parse(&json!({"command": ["python"], "timeoutMs": 0})).is_err());
}

/// W11's search bridge and W14's document worker share one channel: declaring either must not
/// disturb the other, and neither default may move.
#[test]
fn the_search_bridge_and_the_document_worker_travel_together() {
    let declared = HostTools::parse(Some(
        &json!({
            "webSearch": {
                "backend": "baidu",
                "via": "host",
                "hostCommand": ["C:/py/python.exe", "-m", "pet.assistant.host_services"],
                "maxResults": 5,
            },
            "documentWorker": {
                "command": ["C:/py/python.exe", "-m", "pet.document_worker"],
                "formats": ["pdf"],
                "render": true,
                "ocr": true,
            },
        })
        .to_string(),
    ));
    assert!(
        matches!(declared.web_search, Some(pet_tools::SearchSource::Host(_))),
        "the host-served engine must still be there: {:?}",
        declared.web_search_problem
    );
    assert_eq!(declared.document_workers.len(), 1);
    assert!(declared.document_workers[0].can_recognise());
    assert_eq!(
        declared.document_workers[0].formats,
        vec!["pdf".to_string()]
    );
    assert_eq!(declared.workers_for("docx").len(), 0);

    // Neither one, declared alone, invents the other.
    let only_worker = HostTools::parse(Some(
        &json!({"documentWorker": {"command": ["python"], "formats": ["pdf"]}}).to_string(),
    ));
    assert!(only_worker.web_search.is_none());
    assert!(only_worker.web_search_problem.is_none());
    let silent = HostTools::parse(None);
    assert!(silent.document_workers.is_empty());
    assert!(silent.document_worker_problem.is_none());
    assert!(silent.is_empty());
}

// ---------------------------------------------------------------- continuation & session reuse

fn session_python_worker(dir: &Path, mode: &str) -> (Vec<String>, PathBuf, PathBuf, PathBuf) {
    let script = dir.join("session_worker.py");
    let log = dir.join("session.log");
    let flag = dir.join("release.flag");
    let marker = dir.join("finished.marker");
    for path in [&log, &flag, &marker] {
        let _ = std::fs::remove_file(path);
    }
    std::fs::write(
        &script,
        r#"
import json, os, sys, time

log_path, mode, flag_path, marker_path = sys.argv[1:5]

def log(event, **fields):
    record = {"event": event}
    record.update(fields)
    with open(log_path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

pages = {1: "PAGE-ONE\n", 2: "PAGE-TWO\n", 3: "PAGE-THREE\n"}
if mode == "empty_then_stall":
    pages = {1: "", 2: "PAGE-TWO\n"}

def reply_for(selected, next_page):
    out = []
    for number in selected:
        text = pages.get(number, "")
        out.append({
            "page": number,
            "basis": "empty_page" if text == "" else "text_layer",
            "text": text,
            "renderSha256": None,
            "blocks": [],
        })
    return {
        "version": 1,
        "type": "reply",
        "status": "ok",
        "workerVersion": "fake-session",
        "capabilities": {"textLayer": True, "render": False, "ocr": False},
        "pages": out,
        "nextPage": next_page,
    }

log("start", pid=os.getpid())
log("parse")
served_first = False
for line in sys.stdin:
    if not line.strip():
        continue
    request = json.loads(line)
    asked = [page for page in (request.get("pages") or []) if page]
    log("request", pages=asked)
    if mode == "multi_pages":
        batch = asked[:1] if asked else [1]
        last = batch[-1]
        reply = reply_for(batch, last + 1 if last < len(pages) else None)
    elif mode == "stall_marker":
        if not asked and not served_first:
            reply = reply_for([1], 2)
        else:
            time.sleep(1.2)
            with open(marker_path, "w", encoding="utf-8") as stream:
                stream.write("finished")
            reply = reply_for([2], None)
    else:
        if asked and asked[0] == 2 and os.path.exists(flag_path):
            reply = reply_for([2], None)
        elif not asked and not served_first:
            reply = reply_for([1], 2)
        else:
            time.sleep(30)
            continue
    served_first = True
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()
log("eof")
"#,
    )
    .expect("write session worker");
    (
        vec![
            "python".to_string(),
            script.to_string_lossy().to_string(),
            log.to_string_lossy().to_string(),
            mode.to_string(),
            flag.to_string_lossy().to_string(),
            marker.to_string_lossy().to_string(),
        ],
        log,
        flag,
        marker,
    )
}

fn session_events(log: &Path) -> Vec<Value> {
    std::fs::read_to_string(log)
        .unwrap_or_default()
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .collect()
}

fn event_kind(events: &[Value], kind: &str) -> usize {
    events
        .iter()
        .filter(|event| event["event"] == json!(kind))
        .count()
}

#[cfg(windows)]
#[test]
fn doc_read_reuses_one_worker_process_across_batches() {
    let dir = temp_dir("worker-session-reuse");
    let path = pdf_fixture(&dir);
    let (command, log, _flag, _marker) = session_python_worker(&dir, "multi_pages");
    let attachment = declaration(&command, json!({"timeoutMs": 3_000, "maxPages": 1}));
    let runtime = runtime();
    let execution = run_pdf(&runtime, &dir, &path, HostWiring::declared(&attachment));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let report = output_json(&execution);
    assert_eq!(
        report["text"], "PAGE-ONE\n\nPAGE-TWO\n\nPAGE-THREE",
        "{report}"
    );
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert_eq!(report["worker"]["processExit"], 0, "{report}");
    let events = session_events(&log);
    assert_eq!(
        event_kind(&events, "start"),
        1,
        "all batches must use one worker process: {events:?}"
    );
    assert_eq!(
        event_kind(&events, "parse"),
        1,
        "the document must be parsed once for the whole read: {events:?}"
    );
    let requests: Vec<Value> = events
        .iter()
        .filter(|event| event["event"] == json!("request"))
        .map(|event| event["pages"].clone())
        .collect();
    assert_eq!(
        requests,
        vec![json!([]), json!([2]), json!([3])],
        "three batches over one connection: {events:?}"
    );
    assert_eq!(
        event_kind(&events, "eof"),
        1,
        "the shared connection's stdin must be closed when the read ends: {events:?}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(windows)]
#[test]
fn doc_read_partial_worker_continues_from_its_cursor_without_an_empty_loop() {
    let dir = temp_dir("worker-continuation-stall");
    let path = pdf_fixture(&dir);
    let (command, _log, flag, _marker) = session_python_worker(&dir, "stall_after_first");
    let attachment = declaration(&command, json!({"timeoutMs": 1_000, "maxPages": 1}));
    let runtime = runtime();

    let first = run_pdf(&runtime, &dir, &path, HostWiring::declared(&attachment));
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let first_report = output_json(&first);
    assert_eq!(first_report["text"], "PAGE-ONE", "{first_report}");
    assert_eq!(first_report["hasMore"], true, "{first_report}");
    assert_eq!(first_report["worker"]["partial"], true, "{first_report}");
    assert_eq!(
        first_report["worker"]["nextPage"],
        json!(2),
        "{first_report}"
    );
    let cursor = first_report["nextStartChar"]
        .as_u64()
        .expect("partial read has a continuation offset");
    assert_eq!(cursor as usize, "PAGE-ONE".chars().count());
    let next_page = first_report["worker"]["nextPage"]
        .as_u64()
        .expect("partial read carries the worker cursor");

    let second = run_with(
        &runtime,
        &dir,
        json!({"path": path.display().to_string(), "startChar": cursor}),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_ne!(
        second.outcome,
        Outcome::Succeeded,
        "a continuation timeout with no new page must not be a clean success: {:?} {}",
        second,
        second.summary
    );

    let third = run_with(
        &runtime,
        &dir,
        json!({
            "path": path.display().to_string(),
            "startChar": cursor,
            "nextPage": next_page
        }),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_ne!(
        third.outcome,
        Outcome::Succeeded,
        "resumed timeout must be reported, not hidden as chars=0: {:?} {}",
        third,
        third.summary
    );

    std::fs::write(&flag, b"release").expect("release the resumed page");
    let fourth = run_with(
        &runtime,
        &dir,
        json!({
            "path": path.display().to_string(),
            "startChar": cursor,
            "nextPage": next_page
        }),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_eq!(fourth.outcome, Outcome::Succeeded, "{}", fourth.summary);
    let fourth_report = output_json(&fourth);
    assert_eq!(
        fourth_report["worker"]["backend"], "worker",
        "{fourth_report}"
    );
    assert_eq!(fourth_report["hasMore"], false, "{fourth_report}");
    assert_eq!(
        fourth_report["nextStartChar"],
        Value::Null,
        "{fourth_report}"
    );
    assert_eq!(fourth_report["startChar"], json!(cursor), "{fourth_report}");
    let tail = fourth_report["text"].as_str().unwrap_or_default();
    assert!(tail.contains("PAGE-TWO"), "{fourth_report}");
    assert_eq!(
        format!(
            "{}{}",
            first_report["text"].as_str().unwrap_or_default(),
            tail
        ),
        "PAGE-ONE\n\nPAGE-TWO",
        "continuation preserves ordinary character offsets"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(windows)]
#[test]
fn doc_read_resumes_a_partial_worker_after_the_explicit_deadline_expires() {
    let dir = temp_dir("worker-continuation-deadline");
    let path = pdf_fixture(&dir);
    let (command, log, flag, _marker) = session_python_worker(&dir, "stall_after_first");
    let attachment = declaration(&command, json!({"timeoutMs": 8_000, "maxPages": 1}));
    let runtime = runtime();

    let first = run_with(
        &runtime,
        &dir,
        json!({
            "path": path.display().to_string(),
            "timeoutMs": 1_500
        }),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let first_report = output_json(&first);
    assert_eq!(first_report["text"], "PAGE-ONE", "{first_report}");
    assert_eq!(first_report["worker"]["partial"], true, "{first_report}");
    assert_eq!(
        first_report["worker"]["nextPage"],
        json!(2),
        "{first_report}"
    );
    let reason = first_report["worker"]["partialReason"]
        .as_str()
        .unwrap_or_default();
    assert!(
        reason.contains("explicit deadline"),
        "the partial reason names the expired deadline: {reason}"
    );
    let cursor = first_report["nextStartChar"].as_u64().expect("cursor");

    std::fs::write(&flag, b"release").expect("release the resumed page");
    let second = run_with(
        &runtime,
        &dir,
        json!({"path": path.display().to_string(), "startChar": cursor}),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    let second_report = output_json(&second);
    assert_eq!(second_report["hasMore"], false, "{second_report}");
    assert_eq!(
        second_report["nextStartChar"],
        Value::Null,
        "{second_report}"
    );
    assert_eq!(
        format!(
            "{}{}",
            first_report["text"].as_str().unwrap_or_default(),
            second_report["text"].as_str().unwrap_or_default()
        ),
        "PAGE-ONE\n\nPAGE-TWO"
    );

    let events = session_events(&log);
    let starts: Vec<usize> = events
        .iter()
        .enumerate()
        .filter(|(_, event)| event["event"] == json!("start"))
        .map(|(index, _)| index)
        .collect();
    assert_eq!(
        starts.len(),
        2,
        "one process for the timeout and one for the resume: {events:?}"
    );
    let resumed_requests: Vec<Value> = events[starts[1]..]
        .iter()
        .filter(|event| event["event"] == json!("request"))
        .map(|event| event["pages"].clone())
        .collect();
    assert!(
        resumed_requests
            .first()
            .map(|pages| pages.as_array().and_then(|items| items.first()) == Some(&json!(2)))
            .unwrap_or(false),
        "the resumed call must carry nextPage 2 to the worker, not restart at page one: {resumed_requests:?}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(windows)]
#[test]
fn doc_read_empty_first_page_does_not_loop_forever() {
    let dir = temp_dir("worker-empty-page-loop");
    let path = pdf_fixture(&dir);
    let (command, _log, flag, _marker) = session_python_worker(&dir, "empty_then_stall");
    let attachment = declaration(&command, json!({"timeoutMs": 1_000, "maxPages": 1}));
    let runtime = runtime();

    let first = run_pdf(&runtime, &dir, &path, HostWiring::declared(&attachment));
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let first_report = output_json(&first);
    assert_eq!(first_report["chars"], 0, "{first_report}");
    assert_eq!(first_report["hasMore"], true, "{first_report}");
    assert_eq!(first_report["nextStartChar"], 0, "{first_report}");
    assert_eq!(
        first_report["worker"]["nextPage"],
        json!(2),
        "{first_report}"
    );
    assert_eq!(
        first_report["pages"][0]["basis"], "empty_page",
        "{first_report}"
    );

    let second = run_with(
        &runtime,
        &dir,
        json!({"path": path.display().to_string(), "startChar": 0, "nextPage": 2}),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_ne!(
        second.outcome,
        Outcome::Succeeded,
        "the empty continuation page must not repeat as a clean zero-character success: {:?} {}",
        second,
        second.summary
    );

    std::fs::write(&flag, b"release").expect("release the resumed page");
    let third = run_with(
        &runtime,
        &dir,
        json!({"path": path.display().to_string(), "startChar": 0, "nextPage": 2}),
        HostWiring::declared(&attachment),
        CancelToken::new(),
    );
    assert_eq!(third.outcome, Outcome::Succeeded, "{}", third.summary);
    let third_report = output_json(&third);
    assert_eq!(third_report["hasMore"], false, "{third_report}");
    assert_eq!(third_report["nextStartChar"], Value::Null, "{third_report}");
    let tail = third_report["text"].as_str().unwrap_or_default();
    assert!(tail.contains("PAGE-TWO"), "{third_report}");
    assert_eq!(
        format!(
            "{}{}",
            first_report["text"].as_str().unwrap_or_default(),
            tail
        ),
        "\n\nPAGE-TWO"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(windows)]
#[test]
fn doc_read_timeout_ms_boundaries_refuse_overflow_and_honour_small_deadlines() {
    let dir = temp_dir("worker-timeout-boundaries");
    let path = pdf_fixture(&dir);
    let (stall_command, _log, _flag, _marker) = session_python_worker(&dir, "stall_after_first");
    let stall_declaration = declaration(&stall_command, json!({"timeoutMs": 8_000}));
    let runtime = runtime();
    let ctx = context(&dir, "operation:w14-timeout-boundaries");
    let tool = pet_tools::registry_with_host(&dir, HostWiring::declared(&stall_declaration))
        .get("doc.read")
        .expect("doc.read");

    let error = tool
        .prepare(
            &json!({"path": path.display().to_string(), "timeoutMs": u64::MAX}),
            &ctx,
        )
        .expect_err("timeoutMs=u64::MAX cannot be a deadline and must be refused");
    assert_eq!(error.class, ErrorClass::InvalidInput);
    assert!(
        error.message.contains("timeoutMs"),
        "the refusal names the parameter: {}",
        error.message
    );

    let prepared = tool
        .prepare(
            &json!({"path": path.display().to_string(), "timeoutMs": 1}),
            &ctx,
        )
        .expect("1 ms is a valid explicit deadline");
    let execution = runtime.block_on(tool.execute(&prepared, ctx.clone(), CancelToken::new()));
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "a 1 ms deadline against a silent worker must fail: {:?}",
        execution
    );
    assert!(
        execution.summary.contains("explicit deadline"),
        "the 1 ms deadline must not be silently ignored: {}",
        execution.summary
    );

    let normal_dir = temp_dir("worker-timeout-normal");
    let normal_path = pdf_fixture(&normal_dir);
    let (normal_command, _log, _flag, _marker) = session_python_worker(&normal_dir, "multi_pages");
    let normal_declaration =
        declaration(&normal_command, json!({"timeoutMs": 8_000, "maxPages": 1}));
    let normal_ctx = context(&normal_dir, "operation:w14-timeout-normal");
    let normal_tool =
        pet_tools::registry_with_host(&normal_dir, HostWiring::declared(&normal_declaration))
            .get("doc.read")
            .expect("doc.read");
    let prepared = normal_tool
        .prepare(
            &json!({"path": normal_path.display().to_string(), "timeoutMs": 60_000}),
            &normal_ctx,
        )
        .expect("a normal explicit deadline is accepted");
    let execution =
        runtime.block_on(normal_tool.execute(&prepared, normal_ctx.clone(), CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let report = output_json(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    let _ = std::fs::remove_dir_all(&dir);
    let _ = std::fs::remove_dir_all(&normal_dir);
}

#[cfg(windows)]
#[test]
fn doc_worker_call_rejects_an_unrepresentable_deadline_before_spawning() {
    let dir = temp_dir("worker-deadline-overflow");
    let path = pdf_fixture(&dir);
    let (command, log, _flag, _marker) = session_python_worker(&dir, "multi_pages");
    let worker = DocumentWorker::parse(&json!({
        "command": command,
        "formats": ["pdf"],
        "timeoutMs": 8_000,
    }))
    .expect("worker declaration");
    let request = DocumentRequest {
        operation: "read_pages".to_string(),
        path: pet_kernel::paths::display_path(&path),
        sha256: pet_kernel::canonical::sha256_digest(&std::fs::read(&path).expect("fixture")),
        pages: Vec::new(),
        ocr: "auto".to_string(),
        dpi: 150,
        max_pixels_per_page: 8_000_000,
    };
    let result = pet_tools::doc_worker::call_with_deadline(
        &worker,
        &request,
        &CancelToken::new(),
        Some(Duration::from_millis(u64::MAX)),
    );
    let failure = result.expect_err("an unrepresentable deadline must be an explicit error");
    assert!(
        failure.reason.contains("timeoutMs") || failure.reason.contains("deadline"),
        "the refusal names the deadline: {}",
        failure.reason
    );
    assert!(
        !log.exists(),
        "nothing may be spawned when the deadline cannot be represented: {:?}",
        session_events(&log)
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(windows)]
#[test]
fn a_timed_out_batch_session_stops_the_reused_worker() {
    let dir = temp_dir("worker-session-timeout-cleanup");
    let path = pdf_fixture(&dir);
    let (command, _log, _flag, marker) = session_python_worker(&dir, "stall_marker");
    let attachment = declaration(&command, json!({"timeoutMs": 500, "maxPages": 1}));
    let runtime = runtime();
    let execution = run_pdf(&runtime, &dir, &path, HostWiring::declared(&attachment));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let report = output_json(&execution);
    assert_eq!(report["worker"]["partial"], true, "{report}");
    assert_eq!(report["text"], "PAGE-ONE", "{report}");
    std::thread::sleep(Duration::from_millis(1_600));
    assert!(
        !marker.exists(),
        "the worker was not stopped when the batch after the first one timed out"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
