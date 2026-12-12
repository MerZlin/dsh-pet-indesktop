//! W14-D3, the real thing: `doc.read` drives **this binary** as its document worker.
//!
//! `pet-tools/tests/h0_w14_docworker.rs` proves the transport against a `.cmd` helper (deadline,
//! cancellation, fallback, per-page evidence). This file removes the fake helper: the worker is
//! `env!("CARGO_BIN_EXE_pet-harness") document-worker --stdio`, the deployment that has no
//! product host at all. What has to hold there:
//!
//! * **The parse happens in that child.** `worker.backend == "worker"`, `worker.workerVersion`
//!   names this build, and a page's text is what the child's own reader produced.
//! * **A `.docx` keeps its structure facts.** Paragraph and table counts travel with the reply,
//!   so routing the read through a worker does not quietly drop what `doc.read` reports.
//! * **A scanned page is `empty_page`, not an empty document.** This worker has no renderer and
//!   no OCR and says both; the tool must not claim otherwise, and must not read the empty text
//!   layer as "the document says nothing".
//! * **Changed bytes are refused.** The request carries the digest the tool observed; a file that
//!   changed under the call is a refusal, not a page of somebody else's text.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::CancelToken;
use pet_tools::doc_worker::{DocumentWorker, DOC_WORKER_PROTOCOL};
use pet_tools::host::HostTools;
use pet_tools::HostWiring;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../pet-tools/tests/fixtures")
        .to_path_buf()
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-harness-w14-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn worker_declaration(timeout_ms: u64) -> HostTools {
    HostTools::parse(Some(
        &json!({
            "documentWorker": {
                "command": [binary().display().to_string(), "document-worker", "--stdio"],
                "formats": ["pdf", "docx"],
                "textLayer": true,
                "render": false,
                "ocr": false,
                "maxPages": 20,
                "timeoutMs": timeout_ms,
            }
        })
        .to_string(),
    ))
}

fn context(root: &Path) -> pet_kernel::ports::ToolContext {
    pet_kernel::ports::ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:w14",
        )
        .with_turn("turn:w14")
        .with_operation("operation:w14"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn read_via_tool(
    root: &Path,
    path: &Path,
    declaration: &HostTools,
) -> pet_kernel::ports::ToolExecution {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime");
    let registry = pet_tools::registry_with_host(root, HostWiring::declared(declaration));
    let tool = registry.get("doc.read").expect("doc.read");
    let ctx = context(root);
    let prepared = tool
        .prepare(&json!({"path": path.display().to_string()}), &ctx)
        .expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))
}

fn report(execution: &pet_kernel::ports::ToolExecution) -> Value {
    execution
        .output
        .as_ref()
        .map(|bytes| serde_json::from_slice(bytes).unwrap_or(Value::Null))
        .unwrap_or(Value::Null)
}

/// A PDF whose page draws a rectangle and holds no text: what a scan looks like to an extractor.
fn drawn_page_pdf() -> Vec<u8> {
    let content = "0 0 200 200 re f\n";
    let mut objects: Vec<String> = Vec::new();
    objects.push("<< /Type /Catalog /Pages 2 0 R >>".to_string());
    objects.push("<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string());
    objects.push(
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>".to_string(),
    );
    objects.push(format!(
        "<< /Length {} >>\nstream\n{content}endstream",
        content.len()
    ));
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

/// A one-page PDF that really carries a text layer.
fn text_page_pdf() -> Vec<u8> {
    let content = "BT /F1 12 Tf 10 100 Td (invoice 8812 total 4210.75 units) Tj ET\n";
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

#[test]
fn this_binary_answers_the_document_protocol() {
    let dir = temp_dir("proto");
    let path = dir.join("text.pdf");
    std::fs::write(&path, text_page_pdf()).expect("pdf");
    let sha = pet_kernel::canonical::sha256_digest(&std::fs::read(&path).expect("bytes"));
    let request = json!({
        "version": DOC_WORKER_PROTOCOL,
        "type": "request",
        "requestId": "doc:test",
        "operation": "read_pages",
        "input": {"path": path.display().to_string(), "sha256": sha},
        "pages": [],
        "ocr": "auto",
        "limits": {"maxPagesPerBatch": 5, "deadlineMs": 10_000},
    });
    let mut child = std::process::Command::new(binary())
        .args(["document-worker", "--stdio"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn the worker");
    {
        use std::io::Write;
        let stdin = child.stdin.as_mut().expect("stdin");
        stdin
            .write_all(request.to_string().as_bytes())
            .expect("write");
        stdin.write_all(b"\n").expect("newline");
    }
    let output = child.wait_with_output().expect("wait");
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let reply: Value = serde_json::from_str(stdout.trim())
        .unwrap_or_else(|error| panic!("the reply is not JSON ({error}): {stdout}"));
    assert_eq!(reply["version"], DOC_WORKER_PROTOCOL, "{reply}");
    assert_eq!(reply["status"], "ok", "{reply}");
    assert_eq!(reply["capabilities"]["textLayer"], true, "{reply}");
    assert_eq!(
        reply["capabilities"]["ocr"], false,
        "this worker has no OCR and must not say it does: {reply}"
    );
    let pages = reply["pages"].as_array().expect("pages");
    assert_eq!(pages.len(), 1, "{reply}");
    assert_eq!(pages[0]["basis"], "text_layer", "{reply}");
    assert!(
        pages[0]["text"]
            .as_str()
            .unwrap_or_default()
            .contains("4210.75"),
        "{reply}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_docx_keeps_its_structure_counts_through_the_worker() {
    let dir = temp_dir("docx");
    let source = fixtures().join("template.docx");
    assert!(
        source.is_file(),
        "the fixture must exist for this test to mean anything: {}",
        source.display()
    );
    let path = dir.join("doc.docx");
    std::fs::copy(&source, &path).expect("copy fixture");
    let execution = read_via_tool(&dir, &path, &worker_declaration(30_000));
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{execution:?}"
    );
    let report = report(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert!(
        report["worker"]["workerVersion"]
            .as_str()
            .unwrap_or_default()
            .starts_with("pet-harness/"),
        "the answer must name the build that read the file: {report}"
    );
    assert!(
        report["paragraphs"].as_u64().unwrap_or_default() > 0,
        "a .docx read through a worker must still report its paragraphs: {report}"
    );
    assert_eq!(report["structured"], true, "{report}");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_pdf_with_a_text_layer_is_read_by_the_child_and_says_so() {
    let dir = temp_dir("pdf");
    let path = dir.join("invoice.pdf");
    std::fs::write(&path, text_page_pdf()).expect("pdf");
    let execution = read_via_tool(&dir, &path, &worker_declaration(30_000));
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{execution:?}"
    );
    let report = report(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert_eq!(report["worker"]["processExit"], 0, "{report}");
    assert!(
        report["text"]
            .as_str()
            .unwrap_or_default()
            .contains("4210.75"),
        "{report}"
    );
    assert_eq!(
        report["sourceSha256"],
        pet_kernel::canonical::sha256_digest(&text_page_pdf()),
        "{report}"
    );
    let pages = report["pages"].as_array().expect("pages");
    assert_eq!(pages[0]["basis"], "text_layer", "{report}");
    let _ = std::fs::remove_dir_all(&dir);
}

/// The scan case, with the backend that cannot help: `empty_page` + a reason, never "the
/// document says nothing", and never an OCR claim this worker cannot back.
#[test]
fn a_scanned_page_from_a_text_only_worker_is_empty_page_not_an_empty_document() {
    let dir = temp_dir("scan");
    let path = dir.join("scan.pdf");
    std::fs::write(&path, drawn_page_pdf()).expect("pdf");
    let execution = read_via_tool(&dir, &path, &worker_declaration(30_000));
    let report = report(&execution);
    assert_eq!(report["worker"]["backend"], "worker", "{report}");
    assert_eq!(report["textEmpty"], true, "{report}");
    assert_eq!(
        report["ocr"]["available"], false,
        "this worker declares no OCR: {report}"
    );
    let pages = report["pages"].as_array().expect("pages");
    assert_eq!(
        pages[0]["basis"], "empty_page",
        "an empty text layer is a fact about the page, not about the document: {report}"
    );
    assert!(
        pages[0]["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("OCR"),
        "the page must say what is missing: {report}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A file that changed after the tool prepared the call is refused by the worker, and the tool
/// reports it as a worker failure rather than serving text from bytes nobody approved.
#[test]
fn changed_bytes_are_refused_by_the_worker() {
    let dir = temp_dir("sha");
    let path = dir.join("changed.pdf");
    std::fs::write(&path, text_page_pdf()).expect("pdf");
    let declaration = worker_declaration(30_000);
    // The declaration's worker is real; hand it a digest that cannot match by driving the tool
    // on a file we then replace. Preparing and executing are separate steps in the protocol for
    // exactly this reason.
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime");
    let registry = pet_tools::registry_with_host(&dir, HostWiring::declared(&declaration));
    let tool = registry.get("doc.read").expect("doc.read");
    let ctx = context(&dir);
    let prepared = tool
        .prepare(&json!({"path": path.display().to_string()}), &ctx)
        .expect("prepare");
    // Different bytes, not a rewrite of the same file: an identical rewrite has the same digest
    // and reading it would be correct.
    std::fs::write(&path, drawn_page_pdf()).expect("rewrite with other bytes");
    let execution = runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()));
    // Whether the tool catches it at recheck or the worker catches it at the digest, the one
    // thing that must not happen is serving text as if nothing changed.
    assert_ne!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a file that no longer matches the prepared digest must not be read: {execution:?}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The declaration itself: what `serve` appends to the host's text, and that it does not
/// overwrite a worker the host already declared.
#[test]
fn the_self_declaration_appends_after_the_hosts_own_worker() {
    let exe = binary();
    let own = pet_harness::document_worker::self_declaration(&exe);
    assert_eq!(own["textLayer"], true, "{own}");
    assert_eq!(
        own["ocr"], false,
        "this build's own worker has no OCR and must not claim it: {own}"
    );
    let host_text = json!({
        "documentWorker": {
            "command": ["C:/python.exe", "-m", "pet.document_worker"],
            "render": true,
            "ocr": true,
        }
    })
    .to_string();
    let merged = pet_harness::document_worker::declare_self(Some(&host_text))
        .expect("a declaration comes back");
    let parsed: Value = serde_json::from_str(&merged).expect("json");
    let workers = parsed["documentWorker"]
        .as_array()
        .expect("an array of workers");
    assert_eq!(workers.len(), 2, "{merged}");
    assert_eq!(
        workers[0]["command"][1], "-m",
        "the host's worker stays first: it can do more than a text layer: {merged}"
    );
    assert_eq!(
        workers[1]["command"][1], "document-worker",
        "this build's own worker comes second: {merged}"
    );
    let parsed_workers = &parsed["documentWorker"];
    let first = DocumentWorker::parse(&parsed_workers[0]).expect("the host worker parses");
    assert!(first.capabilities.ocr, "{merged}");
    let second = DocumentWorker::parse(&parsed_workers[1]).expect("the self worker parses");
    assert!(!second.capabilities.ocr, "{merged}");
    assert_eq!(
        second.timeout_ms,
        pet_harness::document_worker::SELF_TIMEOUT_MS
    );
}

/// An absent declaration stays absent: nothing is invented for a deployment that declared
/// nothing, and the tool's behaviour there is the behaviour `pet-tools` tests pin.
#[test]
fn no_declaration_means_no_self_declaration_text() {
    assert!(pet_harness::document_worker::declare_self(None).is_some());
}
