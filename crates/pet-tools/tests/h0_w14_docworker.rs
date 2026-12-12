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

use pet_kernel::event::Outcome;
use pet_kernel::ports::ToolContext;
use pet_kernel::CancelToken;
use pet_tools::doc_worker::{DocumentWorker, DOC_WORKER_PROTOCOL};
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
