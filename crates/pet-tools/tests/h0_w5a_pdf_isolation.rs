//! B07, the last half: a PDF parse has **no** killable isolation, and this lane says so
//! instead of pretending otherwise.
//!
//! `doc.read` runs `pdf_extract::extract_text_from_mem` on `tokio::task::spawn_blocking`,
//! under a 64 MiB input ceiling and `catch_unwind`. What that buys: the parse does not
//! block the runtime thread, a panic is reported instead of killing the process, and an
//! input nobody sane would call a document is refused before the parser sees it. What it
//! does **not** buy: the parse cannot be stopped. `spawn_blocking` has no cancel hook, and
//! `catch_unwind` catches unwinds, not loops.
//!
//! The two cases here are the evidence for the decision recorded in
//! `evidence/45/H0-FIX-W5A-2026-11-15.md` §④:
//!
//! 1. `a_blocking_parse_survives_its_outer_timeout` — an outer `tokio::time::timeout`
//!    around blocking work returns `Elapsed` while the work keeps running to completion.
//!    That is why adding a timeout to the PDF path would be a **fake** bound: it would
//!    report a bounded failure while a parser thread kept burning the process.
//! 2. `the_pdf_path_claims_no_isolation_it_does_not_have` — a structural guard on the
//!    source: the PDF branch must go through `spawn_blocking` and must not mention a
//!    timeout. The day someone ships a killable worker (or a timeout), this case fails and
//!    forces that change to be recorded rather than silently assumed.

use std::time::{Duration, Instant};

/// The bound that does not exist. `spawn_blocking` work cannot be aborted — not by
/// `JoinHandle::abort`, not by dropping the handle, not by a timeout wrapping it.
#[tokio::test(flavor = "multi_thread")]
async fn a_blocking_parse_survives_its_outer_timeout() {
    let marker = std::env::temp_dir().join(format!(
        "pet-b07-blocking-{}-{}.txt",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_file(&marker);

    let path = marker.clone();
    let handle = tokio::task::spawn_blocking(move || {
        std::thread::sleep(Duration::from_millis(300));
        std::fs::write(
            &path,
            b"the work finished after the bound had already expired",
        )
    });

    let bounded = tokio::time::timeout(Duration::from_millis(30), handle).await;
    assert!(
        bounded.is_err(),
        "the premise: an outer bound around blocking work expires before the work does"
    );
    // Everything a caller would do next — drop the handle, abort it — is a no-op for a
    // blocking task. Wait past the work's own end and look at what actually happened.
    let started = Instant::now();
    while !marker.exists() && started.elapsed() < Duration::from_secs(5) {
        std::thread::sleep(Duration::from_millis(10));
    }
    let finished = marker.exists();
    let _ = std::fs::remove_file(&marker);
    assert!(
        finished,
        "blocking work kept running after the timeout reported failure: a timeout here \
         bounds the *waiting*, never the work — which is why `doc.read` does not claim one"
    );
}

/// The source-level half, updated for W14-D3: the long parse now runs in a worker that can be
/// killed, and the source has to keep saying so.
///
/// The old version of this audit asserted "the PDF branch goes through `spawn_blocking` and
/// mentions no timeout, because nothing here can be stopped". Both halves of that premise are
/// still true of the **fallback** and neither is true of the answer any more, so the audit now
/// pins the new shape instead:
///
/// 1. the read tries a declared worker **before** it parses anything here
///    (`read_in_worker` appears between `fn execute` and the PDF arm);
/// 2. a fallback into this process is only allowed when no worker *ran* (`failure.ran`) —
///    re-parsing in-process after a worker died would resurrect the unbounded work;
/// 3. no `tokio::time::timeout` around the in-process parse, for the reason the first case in
///    this file measures;
/// 4. the process spawn lives in the transport (`doc_worker.rs` plus the shared
///    `child_wire.rs` it now delegates to, W15-D4) and nowhere in `doc.rs`.
#[test]
fn the_pdf_path_has_a_killable_worker_and_says_so() {
    let problems = worker_gate_problems(
        include_str!("../src/doc.rs"),
        // W15-D4 moved the spawn/kill half of the transport into `child_wire` so the MCP stdio
        // transport could use the same code instead of a second copy. The audit follows the
        // code: both files together are "the transport", and neither half alone is enough —
        // case 5 below still fails a transport that does not spawn *and* kill.
        &format!(
            "{}
{}",
            include_str!("../src/doc_worker.rs"),
            include_str!("../src/child_wire.rs")
        ),
    );
    assert!(
        problems.is_empty(),
        "the PDF path no longer matches the isolation it claims: {problems:?}"
    );
}

#[test]
fn the_worker_gate_still_sees_the_shapes_it_exists_for() {
    let transport = "let child = Command::new(prog); tree.terminate();";
    let good_read = "fn execute() { let w = self.read_in_worker(f, p, s, c); \
                     if failure.ran { return failed(...) } Format::Pdf => { \
                     let joined = tokio::task::spawn_blocking(move || parse()).await; } }";
    assert!(worker_gate_problems(good_read, transport).is_empty());

    // 1. No worker attempt at all: the old unkillable shape.
    let no_worker = "fn execute() { Format::Pdf => { let x = parse(); } }";
    assert!(!worker_gate_problems(no_worker, transport).is_empty());

    // 2. A worker that ran and died, then re-parsed in-process: the defect with a new coat.
    let unconditional_fallback = "fn execute() { let w = self.read_in_worker(..); \
                                  Format::Pdf => { spawn_blocking(parse); } }";
    assert!(!worker_gate_problems(unconditional_fallback, transport).is_empty());

    // 3. A timeout around the unkillable parse, which bounds the waiting and not the work.
    let timed = "fn execute() { let w = self.read_in_worker(..); if failure.ran {} \
                 Format::Pdf => { tokio::time::timeout(a, spawn_blocking(parse)); } }";
    assert!(!worker_gate_problems(timed, transport).is_empty());

    // 4. A process spawn inside the reader itself: one place owns the transport.
    let spawn_here = "fn execute() { let w = self.read_in_worker(..); if failure.ran {} \
                      Format::Pdf => { let c = std::process::Command::new(p); } }";
    assert!(!worker_gate_problems(spawn_here, transport).is_empty());

    // 5. A transport that neither spawns nor kills anything is not a worker transport.
    assert!(!worker_gate_problems(good_read, "nothing to see").is_empty());
}

/// What the read path must and must not contain, given the isolation it now has.
fn worker_gate_problems(doc_source: &str, worker_source: &str) -> Vec<String> {
    let stripped: String = doc_source
        .lines()
        .map(|line| match line.find("//") {
            Some(at) => &line[..at],
            None => line,
        })
        .collect::<Vec<_>>()
        .join("\n");
    let mut problems = Vec::new();
    let Some(execute_at) = stripped.find("fn execute") else {
        return vec!["the read's execute is no longer findable; update this audit".to_string()];
    };
    let Some(pdf_at) = stripped.find("Format::Pdf => {") else {
        return vec!["the PDF branch is no longer findable; update this audit".to_string()];
    };
    if pdf_at < execute_at {
        return vec!["the PDF branch is no longer inside execute; update this audit".to_string()];
    }
    let before = &stripped[execute_at..pdf_at];
    if !before.contains("read_in_worker") {
        problems.push(
            "the read does not try a declared document worker before parsing here: that is the \
             unkillable shape B07 recorded"
                .to_string(),
        );
    }
    if !stripped.contains("failure.ran") {
        problems.push(
            "nothing gates the in-process fallback on whether a worker actually ran: re-parsing \
             after a worker died brings back the unbounded work"
                .to_string(),
        );
    }
    let branch = &stripped[pdf_at..];
    let end = branch.find("Format::").unwrap_or(branch.len());
    let branch_end = branch[end..]
        .find("\n            }\n")
        .map(|at| end + at)
        .unwrap_or(branch.len());
    let branch = &branch[..branch_end];
    if branch.contains("tokio::time::timeout") {
        problems.push(
            "a timeout around the unkillable in-process parse reports a bound it cannot enforce"
                .to_string(),
        );
    }
    if branch.contains("Command::new") {
        problems.push(
            "the reader spawns a process itself; the transport in doc_worker.rs owns that, and \
             two spawn sites would drift"
                .to_string(),
        );
    }
    if !worker_source.contains("Command::new") || !worker_source.contains("terminate") {
        problems.push(
            "the worker transport neither starts a process nor kills one, so the deadline has \
             nothing to enforce"
                .to_string(),
        );
    }
    problems
}

/// A `pages`-page PDF whose every page draws a rectangle and holds a little text.
///
/// Built here rather than borrowed from `doc.rs`'s own tests: this file is the audit of the
/// parse path, and it must not depend on the module it is auditing.
fn synthetic_pdf(pages: usize) -> Vec<u8> {
    let content = "BT /F1 12 Tf 10 100 Td (page text 0123456789) Tj ET\n0 0 200 200 re f\n";
    let mut objects: Vec<String> = Vec::new();
    objects.push("<< /Type /Catalog /Pages 2 0 R >>".to_string());
    let kids: Vec<String> = (0..pages)
        .map(|page| format!("{} 0 R", 3 + page * 2))
        .collect();
    objects.push(format!(
        "<< /Type /Pages /Kids [{}] /Count {pages} >>",
        kids.join(" ")
    ));
    for page in 0..pages {
        objects.push(format!(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents {} 0 R \
             /Resources << /Font << /F1 {} 0 R >> >> >>",
            4 + page * 2,
            5 + page * 2
        ));
        objects.push(format!(
            "<< /Length {} >>\nstream\n{content}endstream",
            content.len()
        ));
        objects.push("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_string());
    }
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

/// Not part of the default suite: it is the measurement the B07 decision record cites.
///
/// Run explicitly: `cargo test -p pet-tools --test h0_w5a_pdf_isolation -- --ignored
/// --nocapture`. It asserts only what is stable (every parse succeeds and takes positive
/// time); the numbers are for the report, not for a machine gate — a wall-clock threshold
/// here would fail on a loaded machine, which is the same "measured on my box" mistake the
/// gate work exists to avoid.
#[test]
#[ignore]
fn pdf_parse_time_is_set_by_the_input_and_by_nothing_else() {
    for pages in [50usize, 200, 800] {
        let bytes = synthetic_pdf(pages);
        let started = Instant::now();
        let text = pdf_extract::extract_text_from_mem(&bytes).expect("the page parses");
        let elapsed = started.elapsed();
        println!(
            "B07 measurement: {pages} page(s), {} byte(s) of input, {} char(s) of text, parsed \
             in {:.1} ms",
            bytes.len(),
            text.chars().count(),
            elapsed.as_secs_f64() * 1000.0
        );
        assert!(elapsed.as_nanos() > 0);
        assert!(!text.trim().is_empty(), "a page with text must yield text");
    }
}
