//! Counterexamples and public-seam tests for `pet_harness::delivery_probe` and
//! `pet-harness verify-delivery`. Browser tests use a real Chromium probe run and
//! never call a visual model.

use std::path::{Path, PathBuf};
use std::process::Command;

use pet_harness::delivery_probe::{
    assess_probe_result, cli_exit_code, discover_deliverable_target, run_delivery_probe,
    tree_sha256, DeliveryProbeOptions, ExpectedResult, EVIDENCE_DIR_NAME, EXIT_FAILED,
    EXIT_UNAVAILABLE, EXIT_UNUSABLE, EXIT_UNVERIFIED, MECHANICAL_FAIL, MECHANICAL_NO_BLOCKER_FAIL,
    MECHANICAL_UNVERIFIED,
};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-delivery-probe-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn python_candidates() -> Vec<String> {
    let mut out = Vec::new();
    if let Some(explicit) = std::env::var_os("PET_PYTHON") {
        out.push(explicit.to_string_lossy().to_string());
    }
    out.push("python".to_string());
    out.push("python3".to_string());
    out
}

fn working_python() -> Option<String> {
    python_candidates().into_iter().find(|candidate| {
        Command::new(candidate)
            .args(["-c", "import sys"])
            .output()
            .map(|out| out.status.success())
            .unwrap_or(false)
    })
}

fn valid_probe_result(
    deliverable: &Path,
    tree: &str,
    started_ms: u64,
    verdict: &str,
    checks: Value,
) -> Value {
    json!({
        "schema": "delivery-probe/1",
        "probeVersion": "0.1.2",
        "generatedAt": "2026-12-23T15:00:00+08:00",
        "startedAtEpochMs": started_ms,
        "finishedAtEpochMs": started_ms + 5_000,
        "probeStatus": "completed",
        "browserEvidenceAvailable": true,
        "qualityVerdict": "unverified",
        "slug": "deliverable",
        "verdict": verdict,
        "source": {"deliverable": display(deliverable), "entryRel": "index.html"},
        "isolation": {
            "root": display(deliverable),
            "copyVerified": true,
            "sourceManifest": {"fileCount": 1, "totalBytes": 10, "treeSha256": tree},
            "manifest": {"treeSha256": tree, "fileCount": 1, "files": []}
        },
        "service": {"entryUrl": "http://127.0.0.1:1234/index.html"},
        "defaultState": {"screenshot": "00-default.png"},
        "phases": [{"name": "phase-initial", "frames": ["phase-initial-0.png"]}],
        "checks": checks,
        "findings": [],
        "artifacts": {"dir": display(deliverable)}
    })
}

fn basic_checks() -> Value {
    json!([
        {"id": "entry_navigated", "status": "pass", "severity": "blocker", "summary": "entry status=200"},
        {"id": "image_decode", "status": "pass", "severity": "major", "summary": "0 broken image(s)"},
        {"id": "motion_evidence", "status": "pass", "severity": "risk", "summary": "motion seen"},
        {"id": "quality_verdict", "status": "unverified", "severity": "major", "summary": "needs reviewer"}
    ])
}

fn expected<'a>(
    deliverable: &'a Path,
    result_path: &'a Path,
    tree_before: Option<String>,
    tree_after: Option<String>,
    run_started_ms: u64,
) -> ExpectedResult<'a> {
    ExpectedResult {
        deliverable,
        result_json_path: result_path,
        tree_before,
        tree_after,
        run_started_epoch_ms: run_started_ms,
    }
}

#[test]
fn tree_sha256_matches_python_manifest_and_ignores_evidence_dir() {
    let root = temp_root("tree-parity");
    let site = root.join("site");
    std::fs::create_dir_all(site.join("node_modules/pkg")).unwrap();
    std::fs::create_dir_all(site.join(EVIDENCE_DIR_NAME).join("old")).unwrap();
    std::fs::write(site.join("index.html"), b"<html>hi</html>").unwrap();
    std::fs::write(site.join("b.css"), b"body{}").unwrap();
    std::fs::write(site.join("node_modules/pkg/a.js"), b"dep").unwrap();
    std::fs::write(site.join(EVIDENCE_DIR_NAME).join("old/result.json"), b"{}").unwrap();

    let rust_hash = tree_sha256(&site).expect("rust tree hash");
    let python = working_python().expect("python is installed on this dev machine");
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/resources/delivery_probe.py");
    let py_code = "import importlib.util,sys,pathlib; s=importlib.util.spec_from_file_location('dp', sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print(m.build_manifest(pathlib.Path(sys.argv[2]), skip_defaults=True)['treeSha256'])";
    let out = Command::new(python)
        .args(["-c", py_code, script, &display(&site)])
        .output()
        .expect("python runs");
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let py_hash = String::from_utf8(out.stdout).unwrap().trim().to_string();
    assert_eq!(rust_hash, py_hash);

    std::fs::write(
        site.join(EVIDENCE_DIR_NAME).join("new.txt"),
        b"more evidence",
    )
    .unwrap();
    std::fs::write(site.join("node_modules/pkg/b.js"), b"dep2").unwrap();
    assert_eq!(tree_sha256(&site).unwrap(), rust_hash);

    std::fs::write(site.join("b.css"), b"body{color:red}").unwrap();
    assert_ne!(tree_sha256(&site).unwrap(), rust_hash);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn result_assessment_rejects_unreadable_stale_copy_and_tree_mismatch() {
    let root = temp_root("assess-negative");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>v1</html>").unwrap();
    let result_path = root.join("out/result.json");
    let tree = tree_sha256(&site).unwrap();
    let run_ms = 1_700_000_000_000u64;
    let started = run_ms + 10;

    let unreadable = assess_probe_result(
        b"{not valid json",
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(unreadable.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!unreadable.browser_evidence_available);
    assert_eq!(unreadable.reason_code.as_deref(), Some("result_unreadable"));

    let doc = valid_probe_result(&site, &tree, started, "unverified", basic_checks());
    let stale = assess_probe_result(
        serde_json::to_string(&doc).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            started + 1,
        ),
    );
    assert_eq!(stale.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!stale.browser_evidence_available);
    assert_eq!(stale.reason_code.as_deref(), Some("stale_result"));

    let mismatch = assess_probe_result(
        serde_json::to_string(&doc).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some("different-tree".into()),
            run_ms,
        ),
    );
    assert_eq!(mismatch.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!mismatch.browser_evidence_available);
    assert!(!mismatch.tree_matches_current);
    assert_eq!(
        mismatch.reason_code.as_deref(),
        Some("tree_fingerprint_mismatch")
    );

    let mut wrong_json_tree = doc.clone();
    wrong_json_tree["isolation"]["sourceManifest"]["treeSha256"] = json!("other");
    let mismatch2 = assess_probe_result(
        serde_json::to_string(&wrong_json_tree).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(mismatch2.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!mismatch2.tree_matches_current);

    let mut copy_bad = doc.clone();
    copy_bad["isolation"]["copyVerified"] = json!(false);
    let copy_ev = assess_probe_result(
        serde_json::to_string(&copy_bad).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(copy_ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!copy_ev.browser_evidence_available);

    let mut other_source = doc.clone();
    other_source["source"]["deliverable"] = json!(display(&root));
    let other_ev = assess_probe_result(
        serde_json::to_string(&other_source).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(other_ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(
        other_ev.reason_code.as_deref(),
        Some("deliverable_mismatch")
    );

    let mut probe_err = doc.clone();
    probe_err["probeError"] = json!({"error": "browser crashed"});
    let err_ev = assess_probe_result(
        serde_json::to_string(&probe_err).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(err_ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!err_ev.browser_evidence_available);

    // A clean probe run is still never exit-0 command-verification pass.
    let clean = assess_probe_result(
        serde_json::to_string(&doc).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            run_ms,
        ),
    );
    assert_eq!(clean.mechanical_status, MECHANICAL_NO_BLOCKER_FAIL);
    assert!(clean.browser_evidence_available);
    assert!(clean.tree_matches_current);
    assert_eq!(clean.quality_verdict, "unverified");
    assert_ne!(cli_exit_code(&clean), 0);
    assert_eq!(cli_exit_code(&clean), EXIT_UNVERIFIED);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn probe_fail_supports_findings_but_unverified_checks_stay_separate() {
    let root = temp_root("assess-fail");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html></html>").unwrap();
    let result_path = site.join("result.json");
    let tree = tree_sha256(&site).unwrap();
    let checks = json!([
        {"id": "image_decode", "status": "fail", "severity": "major", "summary": "1 broken image(s) of 1"},
        {"id": "portable_deployment", "status": "fail", "severity": "risk", "summary": "subpath critical 404"},
        {"id": "motion_evidence", "status": "unverified", "severity": "risk", "summary": "no inter-frame diff"}
    ]);
    let doc = valid_probe_result(&site, &tree, 1_700_000_000_100, "fail", checks);
    let ev = assess_probe_result(
        serde_json::to_string(&doc).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            1_700_000_000_000,
        ),
    );
    assert_eq!(ev.mechanical_status, MECHANICAL_FAIL);
    assert!(ev.browser_evidence_available);
    assert_eq!(ev.probe_verdict, "fail");
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(ev.failed_checks.iter().any(|c| c.id == "image_decode"));
    assert!(ev.blocking_failures.iter().any(|c| c.id == "image_decode"));
    assert!(ev
        .failed_checks
        .iter()
        .any(|c| c.id == "portable_deployment"));
    assert!(!ev.failed_checks.iter().any(|c| c.id == "motion_evidence"));
    assert!(ev
        .unverified_check_ids
        .iter()
        .any(|id| id == "motion_evidence"));
    assert_eq!(cli_exit_code(&ev), EXIT_FAILED);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn deliverable_discovery_picks_final_deliverable_root_not_parent() {
    let root = temp_root("discover");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(workspace.join("deliverable/src")).unwrap();
    std::fs::create_dir_all(workspace.join("src")).unwrap();
    std::fs::create_dir_all(workspace.join("node_modules/x")).unwrap();
    std::fs::write(workspace.join("index.html"), b"root").unwrap();
    std::fs::write(workspace.join("deliverable/index.html"), b"deliv").unwrap();
    std::fs::write(workspace.join("node_modules/x/index.html"), b"dep").unwrap();

    let nested =
        discover_deliverable_target(&workspace, &["deliverable/src/shaders.js".to_string()])
            .expect("nested html target found");
    assert_eq!(nested.deliverable, workspace.join("deliverable"));
    assert_eq!(nested.entry.as_deref(), None);

    let mut paths = vec![
        "src/shaders.js".to_string(),
        "deliverable/src/shaders.js".to_string(),
    ];
    let nested_first = discover_deliverable_target(&workspace, &paths).unwrap();
    assert_eq!(nested_first.deliverable, workspace.join("deliverable"));
    paths.reverse();
    let nested_first_rev = discover_deliverable_target(&workspace, &paths).unwrap();
    assert_eq!(nested_first_rev.deliverable, workspace.join("deliverable"));

    let root_target = discover_deliverable_target(&workspace, &["src/shaders.js".to_string()])
        .expect("root target found");
    assert_eq!(root_target.deliverable, workspace);

    std::fs::remove_file(workspace.join("deliverable/index.html")).unwrap();
    std::fs::write(
        workspace.join("deliverable/page.html"),
        b"<!doctype html><html><body>custom</body></html>",
    )
    .unwrap();
    let custom =
        discover_deliverable_target(&workspace, &["deliverable/page.html".into()]).unwrap();
    assert_eq!(custom.deliverable, workspace.join("deliverable"));
    assert_eq!(custom.entry.as_deref(), Some("page.html"));

    assert!(discover_deliverable_target(&workspace, &["notes.txt".to_string()]).is_none());
    assert!(
        discover_deliverable_target(&workspace, &["node_modules/x/index.html".into()]).is_none()
    );
    assert!(discover_deliverable_target(&workspace, &["../outside/index.html".into()]).is_none());
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn missing_python_degrades_unverified_and_never_reuses_stale_result_file() {
    let root = temp_root("no-python");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>hi</html>").unwrap();
    let out = root.join("out");
    let case_dir = out.join("deliverable");
    std::fs::create_dir_all(&case_dir).unwrap();
    let result_file = case_dir.join("result.json");
    let tree = tree_sha256(&site).unwrap();
    std::fs::write(
        &result_file,
        serde_json::to_string(&valid_probe_result(
            &site,
            &tree,
            1,
            "unverified",
            basic_checks(),
        ))
        .unwrap(),
    )
    .unwrap();

    let mut options = DeliveryProbeOptions::new(&site, &out);
    options.python = Some(PathBuf::from(
        "pet-harness-no-such-python-interpreter-xyz.exe",
    ));
    options.timeout_ms = 5_000;
    let ev = run_delivery_probe(&options);
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!ev.browser_evidence_available);
    assert!(!ev.tree_matches_current || ev.reason_code.is_some());
    assert_eq!(ev.quality_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);

    assert!(
        !result_file.exists(),
        "stale result.json must be removed before a new run"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn missing_browser_degrades_unverified_without_pretending_browser_evidence() {
    let root = temp_root("no-browser");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>hi</html>").unwrap();
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.browser_executable = Some(root.join("no-such-chromium.exe"));
    options.timeout_ms = 60_000;
    let ev = run_delivery_probe(&options);
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert!(!ev.browser_evidence_available);
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(ev.reason_code.is_some());
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    assert!(ev.reason.as_deref().map(|r| !r.is_empty()).unwrap_or(false));
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn cli_verify_delivery_never_exits_zero_for_unverified_or_unavailable() {
    let root = temp_root("cli-missing-browser");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>hi</html>").unwrap();
    let out = root.join("out");
    let exe = PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"));
    let output = Command::new(exe)
        .args([
            "verify-delivery",
            "--deliverable",
            &display(&site),
            "--out",
            &display(&out),
            "--browser-executable",
            &display(&root.join("missing-chrome.exe")),
            "--timeout-ms",
            "60000",
        ])
        .output()
        .expect("run pet-harness verify-delivery");
    let code = output.status.code().unwrap_or(-1);
    assert_ne!(
        code,
        0,
        "unverified must never exit 0: {}",
        String::from_utf8_lossy(&output.stdout)
    );
    assert_eq!(code, EXIT_UNAVAILABLE);
    let stdout: Value = serde_json::from_slice(&output.stdout).expect("stdout is one JSON object");
    assert_eq!(stdout["mechanicalStatus"], "unverified");
    assert_eq!(stdout["browserEvidenceAvailable"], false);
    assert_eq!(stdout["qualityVerdict"], "unverified");
    assert!(stdout["rerunCommand"]["args"].is_array());
    assert_eq!(EXIT_UNUSABLE, 2);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_browser_probe_catches_broken_image_root_404_default_vs_evidence_and_subpath() {
    let root = temp_root("real-browser");
    // Deliverable IS the workspace root: probe evidence dir inside it must not corrupt tree hash.
    let site = root.join("workspace");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("app.js"), b"window.__appLoaded = true;").unwrap();
    std::fs::write(
        site.join("index.html"),
        r#"<!doctype html>
<html><head><meta charset="utf-8"><script src="/app.js"></script></head>
<body style="margin:0;background:#111">
<img id="ref" src="missing-ref.png" width="80" height="80">
<canvas id="c" width="900" height="600" style="width:900px;height:600px"></canvas>
<button id="go" type="button">Toggle</button>
<script>
const c = document.getElementById('c');
const ctx = c.getContext('2d');
let bright = location.search.includes('studio=1');
function draw(t) {
  ctx.fillStyle = bright ? '#f5f2e8' : '#181818';
  ctx.fillRect(0,0,900,600);
  ctx.fillStyle = bright ? '#111' : '#eee';
  ctx.fillRect((t/5)%800, 40, 60, 60);
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
document.getElementById('go').addEventListener('click', () => { bright = !bright; });
</script>
</body></html>"#,
    )
    .unwrap();

    let out = site.join(EVIDENCE_DIR_NAME).join("test-run");
    let mut options = DeliveryProbeOptions::new(&site, &out);
    options.slug = "deliverable".to_string();
    options.evidence_query = Some("studio=1".to_string());
    options.first_frame_timeout_ms = 10_000;
    options.phase_frames = 3;
    options.phase_gap_ms = 200;
    options.frame_window_ms = 500;
    options.interaction_limit = 2;
    options.timeout_ms = 180_000;

    let ev = run_delivery_probe(&options);
    assert_eq!(
        ev.mechanical_status, MECHANICAL_FAIL,
        "probe should catch broken image: {:?} reason={:?}",
        ev.reason_code, ev.reason
    );
    assert!(ev.browser_evidence_available, "evidence: {:#?}", ev.reason);
    assert!(ev.copy_verified);
    assert!(ev.tree_matches_current);
    assert_eq!(ev.quality_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev), EXIT_FAILED);

    let result_path = PathBuf::from(ev.result_json_path.clone().expect("result json path"));
    let raw: Value = serde_json::from_str(&std::fs::read_to_string(&result_path).unwrap()).unwrap();
    let images = raw["defaultState"]["snapshot"]["images"]
        .as_array()
        .unwrap();
    assert!(
        images
            .iter()
            .any(|img| img["naturalWidth"].as_f64() == Some(0.0)),
        "broken image must have naturalWidth=0 in default state: {images:?}"
    );
    let image_check = raw["checks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "image_decode")
        .unwrap();
    assert_eq!(image_check["status"], "fail");

    let portable = raw["checks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "portable_deployment")
        .unwrap();
    assert_eq!(
        portable["status"], "fail",
        "subpath must catch /app.js root-absolute 404: {portable}"
    );
    assert!(raw["deployment"]["subpath"]["runtime"]["badResponses"]
        .as_array()
        .map(|a| a.iter().any(|r| r["status"].as_u64() == Some(404)))
        .unwrap_or(false));

    // Default user state URL had no evidence query; evidence query only ran in evidenceState.
    let entry_url = raw["service"]["entryUrl"].as_str().unwrap();
    assert!(!entry_url.contains("studio=1"));
    let evidence_state = &raw["evidenceState"];
    assert_eq!(evidence_state["query"], "studio=1");
    assert!(evidence_state["url"].as_str().unwrap().contains("studio=1"));
    assert!(
        evidence_state["pixelDiffFromDefault"]
            .as_f64()
            .unwrap_or(0.0)
            > 0.01
    );

    let default_shot = PathBuf::from(ev.default_screenshot.clone().expect("default screenshot"));
    assert!(default_shot.is_file());
    assert!(
        ev.screenshots.len() >= 4,
        "phase screenshots saved for reviewer: {:?}",
        ev.screenshots
    );
    assert!(ev.screenshots.iter().all(|p| Path::new(p).is_file()));

    // Probe wrote inside <site>/.dsh-delivery-evidence and tree hash still matches current source.
    assert_eq!(
        ev.expected_tree_sha256.as_deref(),
        Some(tree_sha256(&site).unwrap().as_str())
    );
    assert_eq!(ev.observed_tree_sha256, ev.expected_tree_sha256);
    assert_eq!(EXIT_UNUSABLE, 2);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// P0 lifecycle counterexamples (real OS processes, not mocked process handles)
// ---------------------------------------------------------------------------

#[cfg(windows)]
fn pid_running(pid: u32) -> bool {
    let filter = format!("PID eq {pid}");
    let out = Command::new("tasklist")
        .args(["/FI", filter.as_str(), "/FO", "CSV", "/NH"])
        .output()
        .expect("tasklist runs");
    let text = String::from_utf8_lossy(&out.stdout);
    text.contains(&format!("\"{pid}\","))
}

#[cfg(unix)]
fn pid_running(pid: u32) -> bool {
    let pid_text = pid.to_string();
    Command::new("kill")
        .args(["-0", pid_text.as_str()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

fn wait_for_pid_gone(pid: u32, max_ms: u64) -> bool {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(max_ms);
    loop {
        if !pid_running(pid) {
            return true;
        }
        if std::time::Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(std::time::Duration::from_millis(40));
    }
}

fn wait_for_file_size_at_least(path: &Path, min: u64, max_wait_ms: u64) -> bool {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(max_wait_ms);
    loop {
        if std::fs::metadata(path)
            .map(|m| m.len() >= min)
            .unwrap_or(false)
        {
            return true;
        }
        if std::time::Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
}

/// Writes a Python probe stub (for `script_override`) that spawns a grandchild via a
/// short-lived middle process. The grandchild's immediate parent exits right away, so a
/// naive `taskkill /T` walk from the Python PID never reaches the grandchild; the
/// grandchild holds inherited stdout/stderr open and writes a heartbeat for up to 20s.
/// The main stub Python writes `active-probe-writes.log` outside `case_dir` every 25ms.
fn write_orphan_grandchild_stub(root: &Path) -> (PathBuf, PathBuf, PathBuf, PathBuf) {
    let hb = root.join("gc-heartbeat.log");
    let ev = root.join("active-probe-writes.log");
    let pid_file = root.join("gc.pid");
    let script = root.join("stubborn_probe.py");
    let lit = |p: &Path| serde_json::to_string(&display(p)).unwrap();
    let body = format!(
        r#"
import os, subprocess, sys, time
from pathlib import Path

HB = {hb}
EV = {ev}
PIDF = {pid_file}

if "--gc-role" in sys.argv:
    Path(PIDF).write_text(str(os.getpid()), encoding="utf-8")
    for _ in range(400):
        try:
            with open(HB, "ab") as f:
                f.write(b"g")
            print("grandchild tick", flush=True)
        except Exception:
            pass
        time.sleep(0.05)
    sys.exit(0)

if "--middle-role" in sys.argv:
    subprocess.Popen(
        [sys.executable, "-u", __file__, "--gc-role"],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    sys.exit(0)

out_dir = sys.argv[sys.argv.index("--out") + 1]
os.makedirs(out_dir, exist_ok=True)
middle = subprocess.Popen(
    [sys.executable, "-u", __file__, "--middle-role"],
    stdout=sys.stdout,
    stderr=sys.stderr,
)
middle.wait(timeout=10)
deadline = time.time() + 5
while time.time() < deadline:
    if os.path.exists(HB) and os.path.getsize(HB) >= 2 and os.path.exists(PIDF):
        break
    time.sleep(0.05)

end = time.time() + 20
while time.time() < end:
    with open(EV, "ab") as f:
        f.write(b"p")
    time.sleep(0.025)
"#,
        hb = lit(&hb),
        ev = lit(&ev),
        pid_file = lit(&pid_file),
    );
    std::fs::write(&script, body).unwrap();
    (script, hb, ev, pid_file)
}

#[test]
fn timeout_with_orphan_pipe_holding_grandchild_returns_bounded_and_kills_tree() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("p0-timeout-orphan");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>stub</html>").unwrap();
    let out = root.join("out");
    let (script, hb, ev_marker, pid_file) = write_orphan_grandchild_stub(&root);

    let mut options = DeliveryProbeOptions::new(&site, &out);
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 2_000;

    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let t0 = std::time::Instant::now();
        let ev = run_delivery_probe(&options);
        let elapsed = t0.elapsed();
        let _ = tx.send((ev, elapsed));
    });

    let (ev, elapsed) = rx.recv_timeout(std::time::Duration::from_secs(15)).expect(
        "run_delivery_probe must return bounded even when an orphan grandchild holds pipes",
    );
    eprintln!("P0MEASURE timeout_return_ms={}", elapsed.as_millis());
    assert!(
        elapsed < std::time::Duration::from_secs(8),
        "probe took too long to stop after timeout: {elapsed:?}"
    );
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(ev.reason_code.as_deref(), Some("probe_timeout"));
    assert_eq!(ev.probe_verdict, "unverified");
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(!ev.browser_evidence_available);
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);

    let pid: u32 = std::fs::read_to_string(&pid_file)
        .expect("grandchild wrote its pid")
        .trim()
        .parse()
        .unwrap();
    assert!(
        wait_for_pid_gone(pid, 3_000),
        "orphan grandchild {pid} is still running after probe timeout"
    );

    let hb1 = std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0);
    let ev1 = std::fs::metadata(&ev_marker).map(|m| m.len()).unwrap_or(0);
    std::thread::sleep(std::time::Duration::from_millis(450));
    assert_eq!(
        std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0),
        hb1,
        "grandchild still writing"
    );
    assert_eq!(
        std::fs::metadata(&ev_marker).map(|m| m.len()).unwrap_or(0),
        ev1,
        "probe writer still writing"
    );

    assert!(!out.join("deliverable/_runner_stdout.log").exists());
    assert!(!out.join("deliverable/_runner_stderr.log").exists());

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn cancel_during_probe_kills_grandchildren_and_stops_evidence_writes_promptly() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("p0-cancel");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>stub</html>").unwrap();
    let out = root.join("out");
    let (script, hb, ev_marker, pid_file) = write_orphan_grandchild_stub(&root);

    let mut options = DeliveryProbeOptions::new(&site, &out);
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 120_000;
    let cancel = options.cancel.clone();

    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let ev = run_delivery_probe(&options);
        let _ = tx.send(ev);
    });

    assert!(
        wait_for_file_size_at_least(&hb, 4, 8_000),
        "grandchild started writing"
    );
    assert!(
        wait_for_file_size_at_least(&ev_marker, 4, 8_000),
        "probe evidence writer active"
    );

    let cancel_at = std::time::Instant::now();
    cancel.cancel("user cancelled review", "2026-12-23T16:00:00+08:00");

    let ev = rx
        .recv_timeout(std::time::Duration::from_secs(5))
        .expect("cancelled probe must return promptly, not keep running for its 120s timeout");
    let cancel_elapsed = cancel_at.elapsed();
    eprintln!("P0MEASURE cancel_return_ms={}", cancel_elapsed.as_millis());
    assert!(
        cancel_elapsed < std::time::Duration::from_millis(3_500),
        "cancel took too long to stop probe tree: {cancel_elapsed:?}"
    );
    assert_eq!(
        ev.mechanical_status, MECHANICAL_UNVERIFIED,
        "cancel is not a mechanical fail"
    );
    assert_eq!(ev.reason_code.as_deref(), Some("cancelled"));
    assert_eq!(ev.probe_verdict, "unverified");
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(!ev.browser_evidence_available);
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);

    let pid: u32 = std::fs::read_to_string(&pid_file)
        .unwrap()
        .trim()
        .parse()
        .unwrap();
    assert!(
        wait_for_pid_gone(pid, 3_000),
        "grandchild {pid} still alive after cancel"
    );

    let hb1 = std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0);
    let ev1 = std::fs::metadata(&ev_marker).map(|m| m.len()).unwrap_or(0);
    std::thread::sleep(std::time::Duration::from_millis(400));
    assert_eq!(
        std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0),
        hb1,
        "grandchild still writing after cancel"
    );
    assert_eq!(
        std::fs::metadata(&ev_marker).map(|m| m.len()).unwrap_or(0),
        ev1,
        "evidence file still being written after cancel"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn real_chromium_probe_stops_promptly_on_cancel_without_failing() {
    let root = temp_root("p0-real-chromium-cancel");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        b"<!doctype html><html><body><canvas id='c' width='300' height='200'></canvas><script>const x=document.getElementById('c').getContext('2d');x.fillRect(0,0,50,50);</script></body></html>",
    )
    .unwrap();
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.timeout_ms = 120_000;
    let cancel = options.cancel.clone();

    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let ev = run_delivery_probe(&options);
        let _ = tx.send(ev);
    });

    std::thread::sleep(std::time::Duration::from_millis(2_500));
    let cancel_at = std::time::Instant::now();
    cancel.cancel("stop chromium probe test", "2026-12-23T16:01:00+08:00");
    let ev = rx
        .recv_timeout(std::time::Duration::from_secs(6))
        .expect("real Chromium probe must stop promptly on cancel");
    eprintln!(
        "P0MEASURE chromium_cancel_return_ms={}",
        cancel_at.elapsed().as_millis()
    );
    assert!(
        cancel_at.elapsed() < std::time::Duration::from_secs(4),
        "cancel too slow: {:?}",
        cancel_at.elapsed()
    );
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(ev.reason_code.as_deref(), Some("cancelled"));
    assert_eq!(ev.quality_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn tree_hash_ignores_symlinks_and_junctions_to_external_directories() {
    let root = temp_root("tree-link-exclude");
    let outside_root = temp_root("tree-link-external-root");
    let outside = outside_root.join("outside");
    std::fs::create_dir_all(&outside).unwrap();
    std::fs::write(outside.join("secret.txt"), b"EXTERNAL-SECRET").unwrap();
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>local</html>").unwrap();

    let baseline = tree_sha256(&site).unwrap();
    let link = site.join("linked-external");
    #[cfg(windows)]
    let created = {
        use std::os::windows::process::CommandExt;
        Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(&link)
            .arg(&outside)
            .creation_flags(0x0800_0000)
            .output()
            .map(|out| out.status.success())
            .unwrap_or(false)
            && link.exists()
    };
    #[cfg(unix)]
    let created = std::os::unix::fs::symlink(&outside, &link).is_ok();
    if created {
        assert_eq!(
            tree_sha256(&site).unwrap(),
            baseline,
            "symlink/junction target outside deliverable must not enter tree hash"
        );
        // Python manifest agrees on the exact same tree hash.
        if let Some(python) = working_python() {
            let script = concat!(env!("CARGO_MANIFEST_DIR"), "/resources/delivery_probe.py");
            let py_code = "import importlib.util,sys,pathlib; s=importlib.util.spec_from_file_location('dp', sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print(m.build_manifest(pathlib.Path(sys.argv[2]), skip_defaults=True)['treeSha256'])";
            let out = Command::new(python)
                .args(["-c", py_code, script, &display(&site)])
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
            assert_eq!(String::from_utf8(out.stdout).unwrap().trim(), baseline);
        }
    }
    let _ = std::fs::remove_dir_all(&root);
    assert!(
        outside.join("secret.txt").is_file(),
        "removing test tree must not delete or traverse into the external junction target"
    );
    let _ = std::fs::remove_dir_all(&outside_root);
}

/// Unix-only process-group lifecycle tests: child is spawned with process_group(0),
/// so killing the negative PGID reaches grandchildren that outlive the Python parent.
/// Statically reviewed on Windows; executed on Unix CI/hosts.
#[cfg(unix)]
#[test]
fn unix_process_group_cancel_and_timeout_kill_grandchild_processes() {
    for use_cancel in [true, false] {
        let python = working_python().expect("python interpreter available");
        let label = if use_cancel { "cancel" } else { "timeout" };
        let root = temp_root(&format!("unix-pg-{label}"));
        let site = root.join("deliverable");
        std::fs::create_dir_all(&site).unwrap();
        std::fs::write(site.join("index.html"), b"<html>stub</html>").unwrap();
        let out = root.join("out");
        let (script, hb, ev_marker, pid_file) = write_orphan_grandchild_stub(&root);

        let mut options = DeliveryProbeOptions::new(&site, &out);
        options.python = Some(PathBuf::from(python));
        options.script_override = Some(script);
        options.timeout_ms = if use_cancel { 120_000 } else { 2_000 };
        let cancel = options.cancel.clone();

        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let ev = run_delivery_probe(&options);
            let _ = tx.send(ev);
        });
        assert!(wait_for_file_size_at_least(&hb, 4, 8_000));
        assert!(wait_for_file_size_at_least(&ev_marker, 4, 8_000));

        let t0 = std::time::Instant::now();
        if use_cancel {
            cancel.cancel("unix group cancel test", "2026-12-23T16:04:00+08:00");
        }
        let ev = rx
            .recv_timeout(std::time::Duration::from_secs(12))
            .expect("unix probe must return bounded");
        assert!(t0.elapsed() < std::time::Duration::from_secs(8));
        assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
        assert_eq!(
            ev.reason_code.as_deref(),
            Some(if use_cancel {
                "cancelled"
            } else {
                "probe_timeout"
            })
        );

        let pid: u32 = std::fs::read_to_string(&pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(
            wait_for_pid_gone(pid, 3_000),
            "grandchild {pid} survived on unix"
        );

        let hb1 = std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0);
        std::thread::sleep(std::time::Duration::from_millis(200));
        assert_eq!(std::fs::metadata(&hb).map(|m| m.len()).unwrap_or(0), hb1);
        let _ = std::fs::remove_dir_all(&root);
    }
}

fn check_of<'a>(
    ev: &'a pet_harness::delivery_probe::DeliveryProbeEvidence,
    id: &str,
) -> &'a pet_harness::delivery_probe::ProbeCheckSummary {
    ev.checks
        .iter()
        .find(|c| c.id == id)
        .unwrap_or_else(|| panic!("check {id} missing from DeliveryProbeEvidence.checks"))
}

#[test]
fn real_html_hud_mismatch_and_mobile_element_offender_caught_with_numbers() {
    let root = temp_root("real-html-hud-mobile");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;background:#123;color:#eee">
<div id="hud" style="position:fixed;left:8px;top:8px;font-size:14px;background:#000;color:#0f0;padding:2px 6px">60 FPS</div>
<div id="wide-card" style="position:fixed;left:0;top:50px;width:560px;height:28px;background:#345"></div>
<canvas id="c" width="640" height="360" style="width:640px;height:360px"></canvas>
<script>
const ctx = document.getElementById('c').getContext('2d');
let k = 0;
function loop() {
  k = (k + 1) % 3;
  const spinUntil = performance.now() + (k === 0 ? 150 : 3);
  while (performance.now() < spinUntil) {}
  ctx.fillStyle = '#222a38'; ctx.fillRect(0, 0, 640, 360);
  ctx.fillStyle = k === 0 ? '#f5f5f5' : '#8fd3ff'; ctx.fillRect(120, 80, 300, 170);
  requestAnimationFrame(loop);
}
requestAnimationFrame(loop);
</script>
</body></html>"##,
    )
    .unwrap();

    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.first_frame_timeout_ms = 8_000;
    options.phase_frames = 2;
    options.phase_gap_ms = 200;
    options.frame_window_ms = 1_200;
    options.interaction_limit = 1;
    options.timeout_ms = 90_000;
    let ev = run_delivery_probe(&options);

    assert!(
        ev.browser_evidence_available,
        "probe must run real browser: {:?}",
        ev.reason
    );
    let hud_check = check_of(&ev, "hud_vs_raf");
    eprintln!(
        "HUD_VS_RAF_MEASURED summary={} status={}",
        hud_check.summary, hud_check.status
    );
    eprintln!(
        "MOBILE_MEASURED summary={}",
        check_of(&ev, "mobile_layout").summary
    );
    assert_eq!(
        hud_check.status, "fail",
        "HUD 60 FPS vs low measured mean FPS must fail: {hud_check:?}"
    );
    assert!(
        hud_check.severity == "major" || hud_check.severity == "blocker",
        "mismatch fail must support substantive rework findings"
    );
    assert!(
        hud_check.summary.contains("60"),
        "summary must carry HUD and measured numbers: {}",
        hud_check.summary
    );
    assert!(ev.failed_checks.iter().any(|c| c.id == "hud_vs_raf"));
    assert!(
        ev.mechanical_status == MECHANICAL_FAIL,
        "mechanicalStatus should be fail so reviewer fail contract applies"
    );

    let mobile_check = check_of(&ev, "mobile_layout");
    assert_eq!(
        mobile_check.status, "fail",
        "element overflow on 390px viewport must fail mobile_layout: {mobile_check:?}"
    );
    let raw: Value = serde_json::from_str(
        &std::fs::read_to_string(ev.result_json_path.as_deref().unwrap()).unwrap(),
    )
    .unwrap();
    let mobile_overflow = &raw["deployment"]["mobile"]["snapshot"]["overflow"];
    assert!(
        mobile_overflow["count"].as_u64().unwrap_or(0) >= 1,
        "SNAPSHOT_JS element overflow offenders recorded: {mobile_overflow}"
    );
    assert_eq!(ev.quality_verdict, "unverified");
    assert_ne!(cli_exit_code(&ev), 0);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn real_html_blocked_external_stuck_zero_vs_visible_error_degradation() {
    let python = working_python();
    assert!(python.is_some(), "python needed for real browser tests");
    let root = temp_root("real-html-offline");
    let stuck = root.join("stuck");
    let visible_err = root.join("visible-err");
    std::fs::create_dir_all(&stuck).unwrap();
    std::fs::create_dir_all(&visible_err).unwrap();

    let loader_style = "position:fixed;left:0;top:0;width:100vw;height:100vh;background:#202020;color:#eee;font-size:26px;display:flex;align-items:center;justify-content:center";
    let stuck_html = format!(
        r#"<!doctype html><html><body style="margin:0">
<div id="loader" class="loading-overlay" style="{loader_style}">Loading 0%</div>
<script>window.__onExtFail = function() {{}};</script>
<script async src="https://cdn.example.invalid/engine.js" onerror="window.__onExtFail()"></script>
</body></html>"#
    );
    std::fs::write(stuck.join("index.html"), stuck_html).unwrap();

    let visible_html = format!(
        r#"<!doctype html><html><body style="margin:0;background:#182028;color:#fff;font-size:24px">
<div id="loader" class="loading-overlay" style="{loader_style}">Loading 0%</div>
<div id="err-banner" class="error-banner" role="alert" style="display:none;padding:24px">外部资源加载失败，已显示降级视图 (Failed to load external engine offline)</div>
<script>
window.__onExtFail = function() {{
  document.getElementById('loader').style.display = 'none';
  document.getElementById('err-banner').style.display = 'block';
}};
</script>
<script async src="https://cdn.example.invalid/engine.js" onerror="window.__onExtFail()"></script>
</body></html>"#
    );
    std::fs::write(visible_err.join("index.html"), visible_html).unwrap();

    let mut opts_stuck = DeliveryProbeOptions::new(&stuck, root.join("out-stuck"));
    opts_stuck.block_external = true;
    opts_stuck.first_frame_timeout_ms = 5_000;
    opts_stuck.phase_frames = 2;
    opts_stuck.phase_gap_ms = 150;
    opts_stuck.frame_window_ms = 400;
    opts_stuck.interaction_limit = 1;
    opts_stuck.timeout_ms = 90_000;
    let ev_stuck = run_delivery_probe(&opts_stuck);
    assert!(
        ev_stuck.browser_evidence_available,
        "stuck probe must run browser: {:?}",
        ev_stuck.reason
    );

    let stuck_ls = check_of(&ev_stuck, "loading_stalled");
    eprintln!(
        "STUCK_MEASURED cold={} ls={} visible={}",
        check_of(&ev_stuck, "cold_start").summary,
        stuck_ls.summary,
        check_of(&ev_stuck, "visible_content").summary
    );
    assert_eq!(
        stuck_ls.status, "fail",
        "stuck 0% loader with no error UI must fail loading_stalled: {stuck_ls:?}"
    );
    assert!(stuck_ls.severity == "major" || stuck_ls.severity == "blocker");
    assert!(
        stuck_ls.summary.contains('%') || stuck_ls.summary.contains("0"),
        "summary has progress numbers: {}",
        stuck_ls.summary
    );
    let stuck_cs = check_of(&ev_stuck, "cold_start");
    assert_eq!(
        stuck_cs.status, "fail",
        "no valid frame beyond first-frame budget must fail cold_start: {stuck_cs:?}"
    );
    assert!(
        stuck_cs.summary.contains("ms") && stuck_cs.summary.chars().any(|c| c.is_ascii_digit())
    );
    assert_ne!(
        check_of(&ev_stuck, "visible_content").status,
        "pass",
        "loader overlay must not count as visible content"
    );
    assert_eq!(ev_stuck.mechanical_status, MECHANICAL_FAIL);
    assert_eq!(ev_stuck.quality_verdict, "unverified");

    let mut opts_err = DeliveryProbeOptions::new(&visible_err, root.join("out-err"));
    opts_err.block_external = true;
    opts_err.first_frame_timeout_ms = 5_000;
    opts_err.phase_frames = 2;
    opts_err.phase_gap_ms = 150;
    opts_err.frame_window_ms = 400;
    opts_err.interaction_limit = 1;
    opts_err.timeout_ms = 90_000;
    let ev_err = run_delivery_probe(&opts_err);
    assert!(
        ev_err.browser_evidence_available,
        "error page probe must run browser: {:?}",
        ev_err.reason
    );

    eprintln!(
        "DEGRADED_MEASURED cold={} ls={} visible={}",
        check_of(&ev_err, "cold_start").summary,
        check_of(&ev_err, "loading_stalled").summary,
        check_of(&ev_err, "visible_content").summary
    );
    assert_ne!(
        check_of(&ev_err, "loading_stalled").status,
        "fail",
        "explicit visible error degradation must not be judged a silent loading stall: {:?}",
        check_of(&ev_err, "loading_stalled")
    );
    assert_ne!(
        check_of(&ev_err, "cold_start").status,
        "fail",
        "explicit visible error fallback must not fail cold_start"
    );
    let raw_err: Value = serde_json::from_str(
        &std::fs::read_to_string(ev_err.result_json_path.as_deref().unwrap()).unwrap(),
    )
    .unwrap();
    let failed_urls: Vec<&str> = raw_err["http"]["requestFailures"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|r| r["url"].as_str())
        .collect();
    assert!(
        failed_urls
            .iter()
            .any(|u| u.contains("cdn.example.invalid")),
        "blocked non-local script failure recorded in HTTP evidence: {failed_urls:?}"
    );
    assert_eq!(raw_err["environment"]["blockExternal"], true);
    assert_eq!(ev_err.quality_verdict, "unverified");
    assert_ne!(cli_exit_code(&ev_err), 0);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn deliverable_discovery_distinguishes_html_documents_from_fragments() {
    let root = temp_root("discover-fragments");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(workspace.join("src")).unwrap();
    std::fs::create_dir_all(workspace.join("pages")).unwrap();
    std::fs::write(
        workspace.join("index.html"),
        b"<!doctype html><html><body>root</body></html>",
    )
    .unwrap();
    std::fs::write(
        workspace.join("src/body.html"),
        b"<canvas id=\"gl\"></canvas>",
    )
    .unwrap();
    std::fs::write(
        workspace.join("pages/custom.html"),
        b"<!doctype html><html><head><title>custom</title></head><body>custom</body></html>",
    )
    .unwrap();

    let fragment = discover_deliverable_target(&workspace, &["src/body.html".to_string()]).unwrap();
    assert_eq!(fragment.deliverable, workspace);
    assert_eq!(fragment.entry.as_deref(), None);

    let custom =
        discover_deliverable_target(&workspace, &["pages/custom.html".to_string()]).unwrap();
    assert_eq!(custom.deliverable, workspace.join("pages"));
    assert_eq!(custom.entry.as_deref(), Some("custom.html"));

    std::fs::remove_file(workspace.join("index.html")).unwrap();
    let fragment_only =
        discover_deliverable_target(&workspace, &["src/body.html".to_string()]).unwrap();
    assert_eq!(fragment_only.deliverable, workspace.join("src"));
    assert_eq!(fragment_only.entry.as_deref(), Some("body.html"));
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// 4K acceptance counterexamples (public seams; red on pre-fix implementation)
// ---------------------------------------------------------------------------

fn find_probe_check<'a>(
    ev: &'a pet_harness::delivery_probe::DeliveryProbeEvidence,
    id: &str,
) -> Option<&'a pet_harness::delivery_probe::ProbeCheckSummary> {
    ev.checks.iter().find(|c| c.id == id)
}

fn run_probe_module_json(py_body: &str) -> Value {
    let python = working_python().expect("python interpreter available");
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/resources/delivery_probe.py");
    let out = Command::new(python)
        .args(["-c", py_body, script])
        .output()
        .expect("run python probe module snippet");
    assert!(
        out.status.success(),
        "python snippet failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "python snippet stdout is not JSON ({e}): {} stderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        )
    })
}

fn fast_real_options(site: &Path, out: &Path) -> DeliveryProbeOptions {
    let mut options = DeliveryProbeOptions::new(site, out);
    options.first_frame_timeout_ms = 12_000;
    options.phase_frames = 2;
    options.phase_gap_ms = 150;
    options.frame_window_ms = 700;
    options.interaction_limit = 1;
    options.timeout_ms = 120_000;
    options
}

fn read_raw_result(ev: &pet_harness::delivery_probe::DeliveryProbeEvidence) -> Value {
    serde_json::from_str(
        &std::fs::read_to_string(ev.result_json_path.as_deref().expect("result json path"))
            .expect("read result.json"),
    )
    .expect("result.json parses")
}

#[test]
fn pure_hud_fps_and_render_buffer_scale_distinguish_dynamic_scale_and_false_claims() {
    let v = run_probe_module_json(
        r#"
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("dp", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
fn = getattr(m, "evaluate_render_buffer", None)
def buf(samples):
    if fn is None:
        return {"missing": True}
    return fn(samples)
print(json.dumps({
    "hud_frames_slash_s": m.parse_hud_fps(["17 FRAMES / S", "2150×1210 RENDER BUFFER"]),
    "hud_unit_first": m.parse_hud_fps(["FRAMES / S 19"]),
    "hud_texture_not_fps": m.parse_hud_fps(["4096² PBR", "4K Procedural", "— FPS"]),
    "dynamic_uniform": buf([{
        "label": "default", "css": [3840, 2160], "dpr": 1.0,
        "buffer": [2000, 1125], "attr": [2000, 1125],
        "hudTexts": ["4K Procedural PBR", "4096×4096 贴图"],
    }]),
    "honest_dynamic": buf([{
        "label": "steady", "css": [3840, 2160], "dpr": 1.0,
        "buffer": [2150, 1210], "attr": [2150, 1210],
        "hudTexts": ["21 FRAMES / S", "2150×1210 RENDER BUFFER"],
    }]),
    "anisotropic_mobile": buf([{
        "label": "mobile", "css": [390, 844], "dpr": 2.0,
        "buffer": [640, 1266], "attr": [640, 1266], "hudTexts": [],
    }]),
    "false_buffer_claim": buf([{
        "label": "default", "css": [1440, 900], "dpr": 1.0,
        "buffer": [1310, 819], "attr": [1310, 819],
        "hudTexts": ["3840×2160 RENDER BUFFER"],
    }]),
    "transient_hud_tick_lag": buf([
        {"label": "default", "css": [3840, 2160], "dpr": 1.0, "buffer": [2803, 1577], "attr": [2803, 1577], "hudTexts": ["5 FRAMES / S", "3149×1771 RENDER BUFFER"]},
        {"label": "phase-initial", "css": [3840, 2160], "dpr": 1.0, "buffer": [2150, 1210], "attr": [2150, 1210], "hudTexts": ["19 FRAMES / S", "2150×1210 RENDER BUFFER"]},
        {"label": "phase-steady", "css": [3840, 2160], "dpr": 1.0, "buffer": [2150, 1210], "attr": [2150, 1210], "hudTexts": ["19 FRAMES / S", "2150×1210 RENDER BUFFER"]},
    ]),
    "persistent_false_claim": buf([
        {"label": "phase-initial", "css": [3840, 2160], "dpr": 1.0, "buffer": [2000, 1125], "attr": [2000, 1125], "hudTexts": ["3840×2160 RENDER BUFFER"]},
        {"label": "phase-steady", "css": [3840, 2160], "dpr": 1.0, "buffer": [2000, 1125], "attr": [2000, 1125], "hudTexts": ["3840×2160 RENDER BUFFER"]},
    ]),
}))
"#,
    );
    assert_eq!(
        v["hud_frames_slash_s"].as_f64(),
        Some(17.0),
        "FRAMES / S must parse: {v}"
    );
    assert_eq!(
        v["hud_unit_first"].as_f64(),
        Some(19.0),
        "unit-first FPS must parse: {v}"
    );
    assert_eq!(
        v["hud_texture_not_fps"].as_f64(),
        None,
        "resolution/texture labels are not FPS"
    );

    let du = &v["dynamic_uniform"];
    assert_eq!(
        du["status"], "pass",
        "uniform 0.52 dynamic scale is a legal policy, not a defect: {du}"
    );
    assert_eq!(
        du["claimMismatch"].as_bool(),
        Some(false),
        "texture label is not a render buffer claim: {du}"
    );
    assert_eq!(
        v["honest_dynamic"]["status"], "pass",
        "honest dynamic scale + matching HUD buffer passes: {v}"
    );
    assert_eq!(
        v["anisotropic_mobile"]["status"], "fail",
        "non-uniform buffer scaling that distorts aspect must fail: {}",
        v["anisotropic_mobile"]
    );
    assert_eq!(
        v["false_buffer_claim"]["status"], "fail",
        "HUD render buffer claim that disagrees with drawingBuffer is false reporting: {}",
        v["false_buffer_claim"]
    );
    assert_eq!(
        v["false_buffer_claim"]["claimMismatch"].as_bool(),
        Some(true)
    );
    assert_eq!(
        v["transient_hud_tick_lag"]["status"], "pass",
        "isolated 1Hz HUD label lag during dynamic-scale transition is not a false claim: {}",
        v["transient_hud_tick_lag"]
    );
    assert_eq!(
        v["transient_hud_tick_lag"]["transientClaimMismatchCount"].as_u64(),
        Some(1),
        "transient HUD lag count still recorded in evidence: {}",
        v["transient_hud_tick_lag"]
    );
    assert_eq!(
        v["persistent_false_claim"]["status"], "fail",
        "persistent false HUD buffer claim across phases must fail: {}",
        v["persistent_false_claim"]
    );
}

#[test]
fn assess_no_blocker_fail_keeps_contract_but_surfaces_risk_fails_and_major_unverified() {
    let root = temp_root("assess-prioritize");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html></html>").unwrap();
    let result_path = root.join("out/site/result.json");
    let tree = tree_sha256(&site).unwrap();
    // Real build_checks() output order: 7 blocker/major pass checks are emitted before
    // cold_start. Four real risk fails plus hud_vs_raf major unverified must all remain
    // inside the 12-item compact reviewer window together with cold_start.
    let built = run_probe_module_json(
        r#"
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("dp", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
url = "http://127.0.0.1:1234/index.html"
canvas = {"visible": True, "attrWidth": 800, "attrHeight": 450, "cssWidth": 800, "cssHeight": 450, "devicePixelRatio": 1.0, "gl": None, "id": "c"}
result = {
    "packageRefs": {"missing": [], "counts": {"missing": 0, "total": 2, "remote": 0}, "resolved": [], "remote": []},
    "runtime": {"pageErrors": [], "consoleErrors": []},
    "defaultState": {
        "snapshot": {
            "images": [], "canvases": [canvas], "hud": [], "bodyTextChars": 120,
            "loading": {"active": False, "overlayVisible": False, "progressPercent": None, "indicatorCount": 0},
            "errorUi": {"visible": False, "messages": []},
            "scroll": {"horizontalOverflow": True, "documentScrollWidth": 1600},
            "overflow": {"count": 0, "top": []},
        },
        "screenshotAnalysis": {"stdLuma": 0.2}, "screenshot": "00-default.png",
    },
    "service": {"entryUrl": url},
    "http": {"responses": [{"url": url, "status": 200, "resourceType": "document"}], "badResponses": [], "requestFailures": []},
    "coldStart": {
        "navError": None, "timeoutMs": 20000, "fcpMs": 300, "loadEventMs": 200,
        "firstCanvasPaintMs": 500, "stableCanvasPaintMs": 800, "budgetExhausted": False,
        "canvasPaint": {"detected": True, "firstCanvasPaintMs": 500, "stableCanvasPaintMs": 800, "elapsedMs": 800, "loaderSkips": 0},
    },
    "endState": {},
    "phases": [{"name": "phase-initial", "raf": {"meanMs": 16.7, "intervals": 20, "p50Ms": 16.6, "fpsFromMean": 59.9}, "maxPixelDiff": 0.01, "loading": {}}],
    "measurementSamples": [],
    "interactions": {"clicks": [{"clickOk": True, "changed": True, "name": "go"}], "pointer": {}},
    "pauseResume": {"status": "unverified", "reason": "Space motion ratio measured", "available": True},
    "deployment": {
        "subpath": {"url": "http://127.0.0.1:1234/deploy/x/index.html", "navError": None, "brokenImages": [],
            "runtime": {"badResponses": [{"resourceType": "script", "status": 404, "url": "http://127.0.0.1:1234/deploy/x/app.js"}], "requestFailures": []}},
        "mobile": {"navError": None, "readiness": {"paintDetected": True, "waitedMs": 1800},
            "snapshot": {"scroll": {"horizontalOverflow": True}, "overflow": {"count": 0, "top": []}, "canvases": [], "hud": []}},
        "fileProtocol": {"strictOffline": True, "contentOk": False, "criticalLocalFailures": [{"url": "file:///x/app.js"}], "corsOrFileErrors": [], "externalRequestAttempts": [], "navError": None},
    },
    "viewportCycle": {},
}
checks = m.build_checks(result)
verdict = m.verdict_from_checks(checks)
by_id = {c["id"]: c for c in checks}
risk_fails = sorted(c["id"] for c in checks if c["status"] == "fail" and c["severity"] == "risk")
assert verdict == "unverified", verdict
assert by_id["cold_start"]["status"] == "pass" and by_id["hud_vs_raf"]["status"] == "unverified"
assert risk_fails == ["file_offline", "horizontal_overflow", "mobile_layout", "portable_deployment"], risk_fails
cs_idx = [c["id"] for c in checks].index("cold_start")
major_pass_before = [c["id"] for c in checks[:cs_idx] if c["status"] == "pass" and c["severity"] in ("blocker", "major")]
assert len(major_pass_before) == 7, major_pass_before
print(json.dumps({"checks": checks, "pythonColdStartIndex": cs_idx, "majorPassBefore": major_pass_before, "riskFails": risk_fails}))
"#,
    );
    eprintln!(
        "REAL_BUILD_CHECKS_FIXTURE pythonColdStartIndex={} majorPassBefore={} riskFails={}",
        built["pythonColdStartIndex"], built["majorPassBefore"], built["riskFails"]
    );
    let checks = built["checks"]
        .as_array()
        .expect("build_checks array")
        .clone();
    let doc = valid_probe_result(
        &site,
        &tree,
        1_700_000_000_100,
        "unverified",
        Value::Array(checks),
    );
    let ev = assess_probe_result(
        serde_json::to_string(&doc).unwrap().as_bytes(),
        &expected(
            &site,
            &result_path,
            Some(tree.clone()),
            Some(tree.clone()),
            1_700_000_000_000,
        ),
    );
    assert_eq!(ev.mechanical_status, MECHANICAL_NO_BLOCKER_FAIL);
    assert_eq!(cli_exit_code(&ev), EXIT_UNVERIFIED);
    assert_ne!(cli_exit_code(&ev), 0);
    let window_ids: Vec<&str> = ev.checks.iter().take(12).map(|c| c.id.as_str()).collect();
    eprintln!(
        "COLD_ORDER_MEASURED pythonColdIndex={} rustColdIndex={:?} windowIds={window_ids:?}",
        built["pythonColdStartIndex"],
        ev.checks.iter().position(|c| c.id == "cold_start")
    );
    assert!(
        ev.checks.iter().take(12).any(|c| c.id == "cold_start"),
        "cold_start must be inside the first 12 compact reviewer checks: {window_ids:?}"
    );
    for risk_id in [
        "horizontal_overflow",
        "portable_deployment",
        "mobile_layout",
        "file_offline",
    ] {
        assert!(
            ev.checks.iter().take(12).any(|c| c.id == risk_id),
            "risk fail {risk_id} must stay inside first 12 checks: {window_ids:?}"
        );
    }
    assert!(
        window_ids.contains(&"hud_vs_raf"),
        "major unverified hud_vs_raf must stay in first 12: {window_ids:?}"
    );
    let position = |id| ev.checks.iter().position(|check| check.id == id).unwrap();
    assert!(
        position("cold_start") < position("pause_resume"),
        "concrete major evidence must precede risk unverified context: {window_ids:?}"
    );
    assert_eq!(
        ev.unverified_check_ids.first().map(String::as_str),
        Some("hud_vs_raf"),
        "major unverified checks must not be crowded out by risk/meta unverified ids: {:?}",
        ev.unverified_check_ids
    );
    let reason = ev.reason.as_deref().unwrap_or("");
    assert!(
        reason.contains("riskFail[4]") && reason.contains("hud_vs_raf"),
        "no_blocker_fail reason must name its risk fail count and major unverified: {reason:?}"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_cold_start_first_paint_uses_navigation_time_origin() {
    let root = temp_root("cold-nav-origin");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    let filler: String =
        "<span style=\"display:inline-block;width:1px;height:1px\"></span>".repeat(30_000);
    let html = format!(
        r#"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820;color:#eee">
<canvas id="c" width="800" height="450" style="width:800px;height:450px"></canvas>
<div id="drawClock" style="font-size:14px;width:320px;height:40px">DRAWN_AT pending</div>
{filler}
<script>
const c = document.getElementById('c');
const ctx = c.getContext('2d');
ctx.fillStyle = '#101820'; ctx.fillRect(0, 0, 800, 450);
let painted = false;
function drawAtDeadline() {{
  if (performance.now() < 2300) {{ setTimeout(drawAtDeadline, 25); return; }}
  ctx.fillStyle = '#e8f4ff'; ctx.fillRect(0, 0, 800, 225);
  ctx.fillStyle = '#2040a0'; ctx.fillRect(0, 225, 800, 225);
  ctx.fillStyle = '#ff8020'; ctx.fillRect(180, 80, 220, 280);
  document.getElementById('drawClock').textContent = 'DRAWN_AT ' + Math.round(performance.now());
  requestAnimationFrame(loop);
}}
function loop(t) {{
  ctx.fillStyle = '#ff8020'; ctx.fillRect(180 + 20 * Math.sin(t / 300), 80, 220, 280);
  requestAnimationFrame(loop);
}}
setTimeout(drawAtDeadline, 0);
</script></body></html>"#
    );
    std::fs::write(site.join("index.html"), html).unwrap();

    let mut options = fast_real_options(&site, &root.join("out"));
    options.interaction_limit = 0;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let raw = read_raw_result(&ev);
    let cs = &raw["coldStart"];
    let painted_at = raw["defaultState"]["snapshot"]["textBlocks"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|b| b["text"].as_str())
        .find_map(|t| {
            t.strip_prefix("DRAWN_AT ")
                .and_then(|n| n.trim().parse::<f64>().ok())
        });
    let first_paint = cs["firstCanvasPaintMs"].as_f64().unwrap_or(-1.0);
    let stable_paint = cs["stableCanvasPaintMs"].as_f64().unwrap_or(-1.0);
    let origin = cs["canvasPaint"]["timeOrigin"].as_str().unwrap_or("");
    eprintln!(
        "COLD_CLOCK_MEASURED origin={origin} firstPaintMs={first_paint} stablePaintMs={stable_paint} drawnAtNavMs={painted_at:?} loadEventMs={:?} gotoWallMs={:?}",
        cs["loadEventMs"], cs["gotoWallMs"]
    );
    assert_eq!(
        origin, "navigation",
        "canvasPaint clock must share navigation start origin: {cs}"
    );
    let painted_at = painted_at.expect("fixture reported draw clock in textBlocks");
    assert!(
        first_paint >= painted_at - 200.0 && stable_paint >= painted_at - 200.0,
        "first/stable canvas paint times ({first_paint}, {stable_paint}) must be on navigation timeline near drawAt={painted_at}"
    );
    assert!(first_paint >= cs["loadEventMs"].as_f64().unwrap_or(0.0) - 50.0);
    assert_eq!(check_of(&ev, "cold_start").status, "pass");
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_space_pause_freezes_motion_without_pause_labelled_button() {
    let root = temp_root("space-pause-freeze");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="960" height="600" style="width:100vw;height:100vh"></canvas>
<div style="position:fixed;left:12px;top:10px;color:#fff;background:#000a;font-size:16px;padding:6px"><kbd>Space</kbd> 暂停</div>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let paused = false, simT = 0, last = performance.now();
window.addEventListener('keydown', (e) => { if (e.code === 'Space') { paused = !paused; e.preventDefault(); } });
function draw() {
  const now = performance.now(), dt = (now - last) / 1000; last = now;
  if (!paused) simT += dt;
  ctx.fillStyle = '#142038'; ctx.fillRect(0, 0, c.width, c.height);
  for (let i = 0; i < 12; i++) {
    ctx.fillStyle = i % 2 ? '#ffd060' : '#40c8ff';
    const x = (simT * 180 + i * 97) % (c.width - 80);
    const y = (simT * 90 + i * 53) % (c.height - 80);
    ctx.fillRect(x, y, 80, 80);
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options = fast_real_options(&site, &root.join("out"));
    options.interaction_limit = 0;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let pause = &read_raw_result(&ev)["pauseResume"];
    let check = check_of(&ev, "pause_resume");
    eprintln!(
        "SPACE_FREEZE_MEASURED check={check:?} pause={}",
        serde_json::to_string(pause)
            .unwrap_or_default()
            .chars()
            .take(1200)
            .collect::<String>()
    );
    assert_eq!(
        pause["available"].as_bool(),
        Some(true),
        "Space shortcut pause must be tested: {pause}"
    );
    assert_eq!(
        check.status, "pass",
        "Space freeze must pass full-res motion check: {check:?}"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_confirmed_pause_with_continuing_motion_fails_as_risk() {
    let root = temp_root("pause-not-freeze");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="960" height="600" style="width:100vw;height:100vh"></canvas>
<div id="st" role="status" style="position:fixed;left:12px;top:10px;color:#fff;background:#000a;font-size:16px;padding:6px">运行中</div>
<button id="pb" type="button" style="position:fixed;left:12px;top:56px;font-size:16px">画面开关</button>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let paused = false, simT = 0, last = performance.now();
function toggle() { paused = !paused; document.getElementById('st').textContent = paused ? '已暂停' : '运行中'; }
document.getElementById('pb').addEventListener('click', toggle);
function draw() {
  const now = performance.now(), dt = (now - last) / 1000; last = now;
  simT += dt;
  ctx.fillStyle = '#142038'; ctx.fillRect(0, 0, c.width, c.height);
  for (let i = 0; i < 12; i++) {
    ctx.fillStyle = i % 2 ? '#ffd060' : '#40c8ff';
    const x = (simT * 180 + i * 97) % (c.width - 80);
    const y = (simT * 90 + i * 53) % (c.height - 80);
    ctx.fillRect(x, y, 80, 80);
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    // Give the control a pause-labelled accessible name so button-based probing also
    // reaches the continuing-motion state and must not call it pass.
    let mut options = fast_real_options(&site, &root.join("out"));
    options.interaction_limit = 0;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let check = check_of(&ev, "pause_resume");
    eprintln!("PAUSE_NONFREEZE_MEASURED check={check:?}");
    assert_eq!(
        check.status, "unverified",
        "unlabelled control that never announces pause semantics stays unverified: {check:?}"
    );

    // Now the same page with an explicit pause label and confirmed PAUSED state.
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="960" height="600" style="width:100vw;height:100vh"></canvas>
<button id="pb" type="button" style="position:fixed;left:12px;top:56px;font-size:16px">暂停</button>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let paused = false, simT = 0, last = performance.now();
const b = document.getElementById('pb');
b.addEventListener('click', () => { paused = !paused; b.textContent = paused ? '继续' : '暂停'; });
function draw() {
  const now = performance.now(), dt = (now - last) / 1000; last = now;
  simT += dt;
  ctx.fillStyle = '#142038'; ctx.fillRect(0, 0, c.width, c.height);
  for (let i = 0; i < 12; i++) {
    ctx.fillStyle = i % 2 ? '#ffd060' : '#40c8ff';
    const x = (simT * 180 + i * 97) % (c.width - 80);
    const y = (simT * 90 + i * 53) % (c.height - 80);
    ctx.fillRect(x, y, 80, 80);
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options2 = fast_real_options(&site, &root.join("out2"));
    options2.interaction_limit = 0;
    let ev2 = run_delivery_probe(&options2);
    assert!(
        ev2.browser_evidence_available,
        "browser evidence: {:?}",
        ev2.reason
    );
    let check2 = check_of(&ev2, "pause_resume");
    eprintln!("PAUSE_LABELLED_NONFREEZE_MEASURED check={check2:?}");
    assert_eq!(
        check2.status, "fail",
        "labelled pause button that switches to resume while picture keeps moving is an observed risk fail: {check2:?}"
    );
    assert_eq!(check2.severity, "risk");
    assert_eq!(ev2.mechanical_status, MECHANICAL_NO_BLOCKER_FAIL);
    assert_eq!(ev2.probe_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev2), EXIT_UNVERIFIED);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_offscreen_drawer_same_page_restore_and_mobile_canvas_aspect() {
    let root = temp_root("drawer-restore");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    let clean_html = r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820;overflow-x:hidden">
<canvas id="c" style="width:100vw;height:100vh;display:block"></canvas>
<div id="drawer" aria-hidden="true" style="position:fixed;top:0;right:0;width:360px;height:100vh;transform:translateX(102%);background:#332244;color:#fff;font-size:18px">材质抽屉面板内容</div>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
function resize() { c.width = innerWidth; c.height = innerHeight; }
window.addEventListener('resize', resize); resize();
let t = 0;
function draw() { t += 0.03; ctx.fillStyle='#142038'; ctx.fillRect(0,0,c.width,c.height); ctx.fillStyle='#60d0ff'; ctx.fillRect((t*80)%(c.width-80), 60, 80, 80); ctx.fillStyle='#ffd060'; ctx.fillRect(40, (t*50)%(c.height-60), 60, 60); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##;
    std::fs::write(site.join("index.html"), clean_html).unwrap();
    let mut options = fast_real_options(&site, &root.join("out-clean"));
    options.interaction_limit = 0;
    options.viewport = (1280, 800);
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let mobile_check = check_of(&ev, "mobile_layout");
    let raw = read_raw_result(&ev);
    let restore_check = find_probe_check(&ev, "viewport_restore");
    let cycle = &raw["viewportCycle"];
    eprintln!(
        "MOBILE_DRAWER_RESTORE_MEASURED mobile={mobile_check:?} restore={restore_check:?} cycleKeys={:?}",
        cycle.as_object().map(|o| o.keys().cloned().collect::<Vec<_>>())
    );
    assert_eq!(
        mobile_check.status, "pass",
        "closed translateX(102%) drawer is offscreen, not horizontal overflow: {mobile_check:?} top={}",
        raw["deployment"]["mobile"]["snapshot"]["overflow"]
    );
    assert!(
        cycle.is_object(),
        "same-page desktop->narrow->desktop cycle evidence required"
    );
    assert_eq!(
        cycle["baseViewport"],
        json!([1280, 800]),
        "options.viewport must reach Python probe"
    );
    assert_eq!(cycle["restored"]["viewport"]["width"].as_u64(), Some(1280));
    let restore_check = restore_check.expect("viewport_restore check present");
    assert_eq!(
        restore_check.status, "pass",
        "clean page recovers narrow and restored desktop: {restore_check:?}"
    );
    assert!(
        raw["deployment"]["mobile"]["readiness"].is_object(),
        "mobile DPR2 load must record readiness wait rather than blind 2s: {}",
        raw["deployment"]["mobile"]
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_mobile_min_backing_width_squash_caught_by_aspect_check() {
    let root = temp_root("mobile-squash");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820;overflow:hidden">
<canvas id="c" style="width:100vw;height:100vh;display:block"></canvas>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
function resize() { c.width = Math.max(640, innerWidth); c.height = innerHeight; }
window.addEventListener('resize', resize); resize();
let t = 0;
function draw() { t += 0.03; ctx.fillStyle='#142038'; ctx.fillRect(0,0,c.width,c.height); ctx.fillStyle='#60d0ff'; ctx.fillRect((t*80)%(c.width-80), 60, 80, 80); ctx.fillStyle='#ffd060'; ctx.fillRect(40, (t*50)%(c.height-60), 60, 60); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options = fast_real_options(&site, &root.join("out"));
    options.interaction_limit = 0;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let mobile = check_of(&ev, "mobile_layout");
    eprintln!(
        "MOBILE_SQUASH_MEASURED mobile={mobile:?} summary={}",
        mobile.summary
    );
    assert_eq!(
        mobile.status, "fail",
        "640-wide canvas backing squeezed into 390 CSS px must fail mobile aspect check: {mobile:?}"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_render_buffer_uniform_dynamic_scale_passes_and_stretch_fails() {
    let root = temp_root("buffer-scale");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" style="width:800px;height:450px"></canvas>
<div style="font-size:18px;color:#eee">4K Procedural PBR · 4096×4096 贴图</div>
<script>
const c = document.getElementById('c');
c.width = 400; c.height = 225;
const ctx = c.getContext('2d');
let t = 0;
function draw() { t += 0.05; ctx.fillStyle='#182848'; ctx.fillRect(0,0,400,225); ctx.fillStyle='#80e0ff'; ctx.fillRect((t*70)%300, 50, 80, 80); ctx.fillStyle='#ffd060'; ctx.fillRect(50, 100 + 20*Math.sin(t), 60, 60); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options = fast_real_options(&site, &root.join("out-uniform"));
    options.interaction_limit = 0;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let uniform = check_of(&ev, "render_buffer_scale");
    eprintln!("BUFFER_UNIFORM_MEASURED {uniform:?}");
    assert_eq!(
        uniform.status, "pass",
        "uniform 0.5 dynamic render scale without false buffer claim is legal: {uniform:?}"
    );

    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" style="width:800px;height:450px"></canvas>
<div style="font-size:18px;color:#eee"><b>3840×2160</b><span> RENDER BUFFER</span></div>
<script>
const c = document.getElementById('c');
c.width = 800; c.height = 225;
const ctx = c.getContext('2d');
let t = 0;
function draw() { t += 0.05; ctx.fillStyle='#182848'; ctx.fillRect(0,0,800,225); ctx.fillStyle='#80e0ff'; ctx.fillRect((t*70)%600, 50, 80, 80); ctx.fillStyle='#ffd060'; ctx.fillRect(50, 100 + 20*Math.sin(t), 60, 60); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options2 = fast_real_options(&site, &root.join("out-stretch"));
    options2.interaction_limit = 0;
    let ev2 = run_delivery_probe(&options2);
    assert!(
        ev2.browser_evidence_available,
        "browser evidence: {:?}",
        ev2.reason
    );
    let stretched = check_of(&ev2, "render_buffer_scale");
    eprintln!("BUFFER_STRETCH_MEASURED {stretched:?}");
    assert_eq!(
        stretched.status, "fail",
        "width ratio 1.0 but height squashed and HUD claims 3840x2160 must fail: {stretched:?}"
    );
    assert_eq!(ev2.mechanical_status, MECHANICAL_NO_BLOCKER_FAIL);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_file_protocol_strict_offline_evidence_preserves_http_contract() {
    let root = temp_root("file-offline");
    let single = root.join("single");
    std::fs::create_dir_all(&single).unwrap();
    std::fs::write(
        single.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="800" height="450" style="width:100vw;height:100vh"></canvas>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let t = 0;
function draw() { t += 0.05; ctx.fillStyle='#182848'; ctx.fillRect(0,0,800,450); ctx.fillStyle='#80e0ff'; ctx.fillRect((t*80)%700, 50, 90, 90); ctx.fillStyle='#ffd060'; ctx.fillRect(60, 120, 70, 70); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut opts1 = fast_real_options(&single, &root.join("out-single"));
    opts1.interaction_limit = 0;
    let ev1 = run_delivery_probe(&opts1);
    assert!(
        ev1.browser_evidence_available,
        "single browser evidence: {:?}",
        ev1.reason
    );
    let raw1 = read_raw_result(&ev1);
    let f1 = find_probe_check(&ev1, "file_offline");
    eprintln!("FILE_SINGLE_MEASURED check={f1:?}");
    assert_eq!(
        f1.map(|c| c.status.as_str()),
        Some("pass"),
        "self-contained file must pass file:// offline: {raw1}"
    );
    assert_eq!(
        raw1["deployment"]["fileProtocol"]["strictOffline"].as_bool(),
        Some(true)
    );
    assert_eq!(
        raw1["deployment"]["fileProtocol"]["externalRequestAttempts"]
            .as_array()
            .map(|a| a.len()),
        Some(0)
    );

    let multi = root.join("multi");
    std::fs::create_dir_all(&multi).unwrap();
    std::fs::write(
        multi.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="800" height="450" style="width:100vw;height:100vh"></canvas>
<script type="module" src="./mod.js"></script>
</body></html>"##,
    )
    .unwrap();
    std::fs::write(
        multi.join("mod.js"),
        b"const c=document.getElementById('c'),ctx=c.getContext('2d');let t=0;function d(){t+=0.05;ctx.fillStyle='#182848';ctx.fillRect(0,0,800,450);ctx.fillStyle='#80e0ff';ctx.fillRect((t*80)%700,50,90,90);ctx.fillStyle='#ffd060';ctx.fillRect(60,120,70,70);requestAnimationFrame(d);}requestAnimationFrame(d);",
    )
    .unwrap();
    let mut opts2 = fast_real_options(&multi, &root.join("out-multi"));
    opts2.interaction_limit = 0;
    let ev2 = run_delivery_probe(&opts2);
    assert!(
        ev2.browser_evidence_available,
        "multi browser evidence: {:?}",
        ev2.reason
    );
    let f2 = find_probe_check(&ev2, "file_offline");
    eprintln!(
        "FILE_MULTI_MEASURED check={f2:?} mechanical={}",
        ev2.mechanical_status
    );
    let f2 = f2.expect("file_offline check emitted for multi-file deliverable");
    assert_eq!(
        f2.status, "fail",
        "ES module CORS failure under file:// must be recorded: {f2:?}"
    );
    assert_eq!(
        f2.severity, "risk",
        "file:// deployment evidence stays risk-level under HTTP contract"
    );
    assert_eq!(ev2.mechanical_status, MECHANICAL_NO_BLOCKER_FAIL);
    assert_eq!(ev2.probe_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev2), EXIT_UNVERIFIED);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn find_chromium_falls_back_to_system_chrome_under_redirected_profile_env() {
    let root = temp_root("chrome-fallback-env");
    let home = root.join("empty-home");
    let pf = root.join("pf");
    let chrome_dir = pf.join("Google/Chrome/Application");
    std::fs::create_dir_all(&chrome_dir).unwrap();
    std::fs::write(chrome_dir.join("chrome.exe"), b"stub-exe").unwrap();
    let home_lit = serde_json::to_string(&display(&home)).unwrap();
    let pf_lit = serde_json::to_string(&display(&pf)).unwrap();
    let body = format!(
        r#"
import importlib.util, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("dp", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
env = {{
    "ProgramFiles": {pf_lit},
    "PATH": "",
    "LOCALAPPDATA": {home_lit} + "/AppData/Local",
}}
found = m.find_chromium(system_name="Windows", env=env, home=Path({home_lit}))
args_hw = m.launch_args("hardware")
args_ss = m.launch_args("swiftshader")
print(json.dumps({{
    "found": str(found) if found else None,
    "hwHasSwiftShader": any("swiftshader" in a.lower() for a in args_hw),
    "hwUsesHardwareAngle": "--use-angle=d3d11" in args_hw,
    "ssExplicit": "--use-angle=swiftshader" in args_ss,
}}))
"#
    );
    let v = run_probe_module_json(&body);
    let found = v["found"].as_str().unwrap_or("");
    assert!(
        found
            .replace('\\', "/")
            .ends_with("Google/Chrome/Application/chrome.exe"),
        "system Chrome fallback must find Chrome under empty profile env: {v}"
    );
    assert_eq!(v["hwHasSwiftShader"].as_bool(), Some(false));
    if cfg!(windows) {
        assert_eq!(v["hwUsesHardwareAngle"].as_bool(), Some(true));
    }
    assert_eq!(v["ssExplicit"].as_bool(), Some(true));
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_html_split_node_frames_per_s_hud_compares_with_raf() {
    let root = temp_root("hud-split-browser");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<div class="stat" style="position:fixed;left:8px;top:8px;color:#0f0;background:#000;font-size:16px;padding:4px;z-index:9"><b id="fpsN">60</b><span>FRAMES / S</span></div>
<canvas id="c" width="800" height="450" style="width:100vw;height:100vh"></canvas>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let t = 0, frames = 0, hudWinStart = performance.now();
function draw(now) {
  t += 0.04;
  ctx.fillStyle = '#142038'; ctx.fillRect(0, 0, c.width, c.height);
  ctx.fillStyle = '#ffd060'; ctx.fillRect(40 + (t * 120) % 300, 80, 120, 120);
  ctx.fillStyle = '#40c8ff'; ctx.fillRect(400 + 80 * Math.sin(t), 180, 140, 140);
  frames += 1;
  if (now - hudWinStart >= 400) {
    const fps = frames * 1000 / (now - hudWinStart);
    document.getElementById('fpsN').textContent = String(Math.round(fps));
    frames = 0; hudWinStart = now;
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let mut options = fast_real_options(&site, &root.join("out"));
    options.interaction_limit = 0;
    options.frame_window_ms = 1_200;
    let ev = run_delivery_probe(&options);
    assert!(
        ev.browser_evidence_available,
        "browser evidence: {:?}",
        ev.reason
    );
    let hud = check_of(&ev, "hud_vs_raf");
    let raw = read_raw_result(&ev);
    let observed: Vec<&Value> = raw["measurementSamples"]
        .as_array()
        .into_iter()
        .flatten()
        .flat_map(|s| s["hudTexts"].as_array().into_iter().flatten())
        .collect();
    eprintln!("SPLIT_HUD_BROWSER_MEASURED check={hud:?} observed={observed:?}");
    assert!(
        observed
            .iter()
            .any(|t| t.as_str().unwrap_or("").contains("FRAMES / S")
                && t.as_str().unwrap_or("").chars().any(|c| c.is_ascii_digit())),
        "combined number + FRAMES / S text must be captured: {observed:?}"
    );
    assert_eq!(
        hud.status, "pass",
        "honest split-node FRAMES / S HUD must compare and pass: {hud:?}"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
#[cfg(windows)]
fn cli_verify_delivery_under_harness_redirected_profile_finds_and_launches_system_chrome() {
    let root = temp_root("cli-harness-env-chrome");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" width="800" height="450" style="width:100vw;height:100vh"></canvas>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
let t = 0;
function draw() { t += 0.05; ctx.fillStyle='#182848'; ctx.fillRect(0,0,800,450); ctx.fillStyle='#80e0ff'; ctx.fillRect((t*80)%700,50,90,90); ctx.fillStyle='#ffd060'; ctx.fillRect(60,120,70,70); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();
    let prof_root = root.join("redirected-profile-vars");
    for sub in ["userprofile", "home", "localappdata", "appdata"] {
        std::fs::create_dir_all(prof_root.join(sub)).unwrap();
    }
    let out = root.join("out");
    let exe = PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"));
    let output = Command::new(exe)
        .args([
            "verify-delivery",
            "--deliverable",
            &display(&site),
            "--out",
            &display(&out),
            "--timeout-ms",
            "120000",
        ])
        .env("USERPROFILE", prof_root.join("userprofile"))
        .env("HOME", prof_root.join("home"))
        .env("LOCALAPPDATA", prof_root.join("localappdata"))
        .env("APPDATA", prof_root.join("appdata"))
        .env_remove("PLAYWRIGHT_BROWSERS_PATH")
        .env_remove("DELIVERY_PROBE_CHROMIUM")
        .output()
        .expect("run pet-harness verify-delivery");
    let stdout: Value = serde_json::from_slice(&output.stdout).unwrap_or_else(|e| {
        panic!(
            "stdout not JSON ({e}): {}",
            String::from_utf8_lossy(&output.stdout)
        )
    });
    eprintln!(
        "HARNESS_ENV_CHROME_MEASURED code={:?} mech={} reasonCode={} reason={}",
        output.status.code(),
        stdout["mechanicalStatus"],
        stdout["reasonCode"],
        stdout["reason"]
    );
    assert_eq!(
        stdout["browserEvidenceAvailable"].as_bool(),
        Some(true),
        "browser must launch via system Chrome fallback under redirected USERPROFILE: {stdout}"
    );
    assert_eq!(stdout["mechanicalStatus"], MECHANICAL_NO_BLOCKER_FAIL);
    assert_eq!(stdout["qualityVerdict"], "unverified");
    assert_ne!(output.status.code(), Some(0));
    assert_eq!(output.status.code(), Some(EXIT_UNVERIFIED));

    let raw: Value = serde_json::from_str(
        &std::fs::read_to_string(stdout["resultJsonPath"].as_str().unwrap()).unwrap(),
    )
    .unwrap();
    let chrome_path = raw["environment"]["chromium"]
        .as_str()
        .unwrap_or("")
        .replace('\\', "/");
    let args: Vec<String> = raw["environment"]["launchArgs"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    eprintln!("HARNESS_ENV_BROWSER={chrome_path} args={args:?}");
    assert!(
        chrome_path.contains("Google/Chrome/Application/chrome.exe")
            || chrome_path.contains("Chromium"),
        "expected system Chrome path from fallback, got {chrome_path}"
    );
    assert_eq!(raw["environment"]["gpuModeEffective"], "hardware");
    assert!(!args
        .iter()
        .any(|a| a.to_lowercase().contains("swiftshader")));
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn default_delivery_probe_options_have_no_fixed_wall_deadline() {
    let options =
        DeliveryProbeOptions::new("D:/nonexistent-probe-target", "D:/nonexistent-probe-out");
    assert_eq!(
        options.timeout_ms, 0,
        "default verify-delivery options must not carry a fixed 180s total wall kill (got {} ms)",
        options.timeout_ms
    );
}

// ---------------------------------------------------------------------------
// Watchdog / no-fixed-total-wall-deadline counterexamples (deterministic, no 150s sleep)
// ---------------------------------------------------------------------------

use pet_harness::delivery_probe::{
    probe_activity_sample, ProbeStopReason, ProbeWatchdog, DEFAULT_PROBE_IDLE_TIMEOUT_MS,
    DEFAULT_PROBE_OUTER_TIMEOUT_MS,
};

#[test]
fn watchdog_progress_past_150s_and_180s_is_never_stopped_and_idle_still_fires() {
    let options = DeliveryProbeOptions::new("D:/nonexistent-target", "D:/nonexistent-out");
    assert_eq!(
        options.timeout_ms, 0,
        "default options run in idle-supervised mode"
    );
    assert!(
        options.idle_timeout_ms >= 60_000,
        "idle backstop must be generous relative to inner 60s operation timeouts: {}",
        options.idle_timeout_ms
    );
    assert_eq!(options.idle_timeout_ms, DEFAULT_PROBE_IDLE_TIMEOUT_MS);
    assert!(
        options.outer_timeout_ms >= 1_800_000,
        "outer backstop must be a generous runaway ceiling (>=30min), not a 150s cap: {}",
        options.outer_timeout_ms
    );
    assert_eq!(options.outer_timeout_ms, DEFAULT_PROBE_OUTER_TIMEOUT_MS);

    let mut wd = ProbeWatchdog::new(&options, 0);
    let mut now = 0u64;
    while now < 300_000 {
        now += 10_000;
        assert_eq!(
            wd.observe(now, true),
            None,
            "continuously progressing probe at {now}ms must never be stopped by a 100/150/180s total wall cap"
        );
    }

    let mut silent_wd = ProbeWatchdog::new(&options, 0);
    let mut t = 0u64;
    while t + 10_000 < options.idle_timeout_ms {
        t += 10_000;
        assert_eq!(
            silent_wd.observe(t, false),
            None,
            "must not declare idle before the configured idle window ({t}ms < {})",
            options.idle_timeout_ms
        );
    }
    assert_eq!(
        silent_wd.observe(options.idle_timeout_ms, false),
        Some(ProbeStopReason::IdleTimeout),
        "genuinely wedged probe with no progress for the full idle window must hit the idle backstop"
    );

    let mut outer_wd = ProbeWatchdog::new(&options, 0);
    let mut t2 = 0u64;
    while t2 + 30_000 < options.outer_timeout_ms {
        t2 += 30_000;
        assert_eq!(outer_wd.observe(t2, true), None);
    }
    assert_eq!(
        outer_wd.observe(options.outer_timeout_ms, true),
        Some(ProbeStopReason::OuterTimeout),
        "outer backstop still bounds an infinitely looping runaway probe"
    );
}

#[test]
fn watchdog_explicit_deadline_is_separate_from_idle_mode() {
    let mut explicit = DeliveryProbeOptions::new("D:/nonexistent-target", "D:/nonexistent-out");
    explicit.timeout_ms = 150_000;
    let mut wd = ProbeWatchdog::new(&explicit, 0);
    assert_eq!(
        wd.observe(100_000, false),
        None,
        "explicit absolute deadline mode follows the caller's explicit budget, not idle default"
    );
    assert_eq!(
        wd.observe(150_000, true),
        Some(ProbeStopReason::HardTimeout),
        "explicit --timeout-ms absolute deadline still fires when caller explicitly asked for it"
    );
}

#[test]
fn probe_activity_sample_tracks_real_file_writes_without_sleep() {
    let root = temp_root("watchdog-activity-sample");
    let case_dir = root.join("case");
    std::fs::create_dir_all(case_dir.join("screenshots")).unwrap();
    std::fs::write(case_dir.join("a.json"), b"1234567890").unwrap();
    let s1 = probe_activity_sample(&case_dir);
    let s1_repeat = probe_activity_sample(&case_dir);
    assert_eq!(
        s1, s1_repeat,
        "identical filesystem state yields identical sample"
    );

    std::fs::write(case_dir.join("_probe_progress.jsonl"), b"line-1\n").unwrap();
    std::fs::write(case_dir.join("screenshots/00-default.png"), vec![7u8; 4096]).unwrap();
    let s2 = probe_activity_sample(&case_dir);
    assert_ne!(
        s1, s2,
        "new progress line and screenshot change activity sample"
    );
    assert!(s2.bytes > s1.bytes);
    assert!(s2.files > s1.files);
    let _ = std::fs::remove_dir_all(root);
}

fn write_probe_stub(root: &Path, body: &str) -> PathBuf {
    let script = root.join("watchdog_stub.py");
    std::fs::write(&script, body).unwrap();
    script
}

fn out_marker_exists(options: &DeliveryProbeOptions) -> bool {
    options
        .out_dir
        .join("deliverable/finished.marker")
        .is_file()
}

#[test]
fn live_supervisor_allows_progress_beyond_scaled_idle_window() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("live-progress-beyond-idle");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>live-progress</html>").unwrap();
    let script = write_probe_stub(
        &root,
        r#"
import sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
case_dir = out / slug
case_dir.mkdir(parents=True, exist_ok=True)
hb = case_dir / "_probe_progress.jsonl"
end = time.monotonic() + 4.0
n = 0
while time.monotonic() < end:
    n += 1
    with open(hb, "a", encoding="utf-8") as f:
        f.write('{"tick": %d}\n' % n)
    time.sleep(0.1)
(case_dir / "finished.marker").write_text("done", encoding="utf-8")
"#,
    );
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 0;
    options.idle_timeout_ms = 1_500;
    options.outer_timeout_ms = 30_000;

    let t0 = std::time::Instant::now();
    let ev = run_delivery_probe(&options);
    let elapsed = t0.elapsed();
    eprintln!(
        "LIVE_PROGRESS_MEASURED elapsedMs={} mech={} reasonCode={:?} marker={}",
        elapsed.as_millis(),
        ev.mechanical_status,
        ev.reason_code,
        out_marker_exists(&options)
    );
    assert!(
        out_marker_exists(&options),
        "stub that kept making progress for 4s (> 2x the 1.5s idle window) must finish on its own, not be killed"
    );
    assert_ne!(ev.reason_code.as_deref(), Some("probe_idle_timeout"));
    assert_ne!(ev.reason_code.as_deref(), Some("probe_timeout"));
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(ev.quality_verdict, "unverified");
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    assert!(elapsed >= std::time::Duration::from_millis(3_500));
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn live_supervisor_idle_backstop_kills_silent_probe_and_preserves_partial_artifacts() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("live-idle-preserve");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>idle-stall</html>").unwrap();
    let script = write_probe_stub(
        &root,
        r#"
import os, sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
case_dir = out / slug
shots = case_dir / "screenshots"
shots.mkdir(parents=True, exist_ok=True)
(case_dir / "pid.txt").write_text(str(os.getpid()), encoding="utf-8")
(shots / "00-default.png").write_bytes(b"partial-screenshot-bytes-before-stall")
(shots / "partial-extra.png").write_bytes(b"partial-extra-frame-bytes")
sys.stdout.flush()
time.sleep(30)
"#,
    );
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 0;
    options.idle_timeout_ms = 1_200;
    options.outer_timeout_ms = 30_000;

    let t0 = std::time::Instant::now();
    let ev = run_delivery_probe(&options);
    let elapsed = t0.elapsed();
    let partial_shot = options
        .out_dir
        .join("deliverable/screenshots/00-default.png");
    eprintln!(
        "LIVE_IDLE_MEASURED elapsedMs={} mech={} reasonCode={:?} partialExists={} evShots={}",
        elapsed.as_millis(),
        ev.mechanical_status,
        ev.reason_code,
        partial_shot.is_file(),
        ev.screenshots.len()
    );
    assert!(
        elapsed < std::time::Duration::from_secs(9),
        "idle backstop must stop a silent probe promptly after its 1.2s window: {elapsed:?}"
    );
    assert_eq!(
        ev.mechanical_status, MECHANICAL_UNVERIFIED,
        "probe idle timeout is never a mechanical fail"
    );
    assert_eq!(ev.reason_code.as_deref(), Some("probe_idle_timeout"));
    assert_eq!(ev.probe_verdict, "unverified");
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(!ev.browser_evidence_available);
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);

    assert!(
        partial_shot.is_file(),
        "partial screenshot produced before the stall must be preserved on disk, not deleted"
    );
    let expected_str = display(&partial_shot);
    assert!(
        ev.screenshots.iter().any(|p| p == &expected_str),
        "preserved partial screenshots must be listed in evidence screenshots: {:?}",
        ev.screenshots
    );
    assert!(!options
        .out_dir
        .join("deliverable/_runner_stdout.log")
        .exists());
    assert!(!options
        .out_dir
        .join("deliverable/_runner_stderr.log")
        .exists());
    let pid: u32 = std::fs::read_to_string(options.out_dir.join("deliverable/pid.txt"))
        .expect("stub pid file preserved")
        .trim()
        .parse()
        .unwrap();
    assert!(
        wait_for_pid_gone(pid, 3_000),
        "stalled probe child {pid} must be reaped/killed"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn cancel_preserves_partial_artifacts_but_marks_unverified() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("cancel-preserve");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>cancel-preserve</html>").unwrap();
    let script = write_probe_stub(
        &root,
        r#"
import sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
case_dir = out / slug
shots = case_dir / "screenshots"
shots.mkdir(parents=True, exist_ok=True)
(shots / "00-default.png").write_bytes(b"partial-before-cancel-screenshot")
(case_dir / "ready.marker").write_text("ready", encoding="utf-8")
time.sleep(30)
"#,
    );
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 0;
    options.idle_timeout_ms = 30_000;
    let cancel = options.cancel.clone();

    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(run_delivery_probe(&options));
    });
    assert!(wait_for_file_size_at_least(
        &root.join("out/deliverable/ready.marker"),
        5,
        8_000
    ));
    let cancel_at = std::time::Instant::now();
    cancel.cancel("parent cancelled review", "2026-12-24T21:00:00+08:00");
    let ev = rx
        .recv_timeout(std::time::Duration::from_secs(8))
        .expect("cancelled probe must return bounded");
    assert!(
        cancel_at.elapsed() < std::time::Duration::from_secs(5),
        "cancel stop must stay prompt: {:?}",
        cancel_at.elapsed()
    );
    let partial_shot = root.join("out/deliverable/screenshots/00-default.png");
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(ev.reason_code.as_deref(), Some("cancelled"));
    assert_eq!(ev.quality_verdict, "unverified");
    assert!(
        !ev.browser_evidence_available,
        "cancelled run is not completed browser evidence"
    );
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    assert!(
        partial_shot.is_file(),
        "partial screenshot completed before cancel must remain on disk"
    );
    assert!(ev.screenshots.iter().any(|p| p == &display(&partial_shot)));
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// Independent review P2-1 / P2-3 closeout counterexamples
// ---------------------------------------------------------------------------

#[test]
fn slow_manifest_hashing_step_progress_survives_scaled_idle_without_background_thread() {
    let python = working_python().expect("python interpreter available");
    let root = temp_root("slow-manifest-hb");
    let site = root.join("deliverable");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>slow-manifest</html>").unwrap();
    for i in 0..11 {
        std::fs::write(
            site.join(format!("asset-{i:02}.bin")),
            format!("payload-{i}"),
        )
        .unwrap();
    }
    let real_script = serde_json::to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/resources/delivery_probe.py"
    ))
    .unwrap();
    let script = root.join("slow_manifest_driver.py");
    let body = format!(
        r#"
import importlib.util, json, sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
deliverable = Path(sys.argv[sys.argv.index("--deliverable") + 1])
case_dir = out / slug
case_dir.mkdir(parents=True, exist_ok=True)
progress = case_dir / "_probe_progress.jsonl"
progress.write_text(json.dumps({{"ms": 0, "stage": "slow_manifest:driver_started"}}) + "\n", encoding="utf-8")
spec = importlib.util.spec_from_file_location("real_dp", {real_script})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m._PROGRESS_PATH = progress
real_sha = m.sha256_file
# Simulate slow storage at the OS file-I/O boundary: real sha256 still runs per file,
# each sub-step (1.0s) is well under the 4.5s idle window, but 12 files take ~12s total
# so only real per-file boundary heartbeats can prevent idle abort. The initial marker
# also covers Python cold start and importing the real probe before its first heartbeat.
def slow_disk_sha(p):
    digest = real_sha(p)
    time.sleep(1.0)
    return digest
m.sha256_file = slow_disk_sha
manifest = m.build_manifest(deliverable, skip_defaults=True)
(case_dir / "manifest-done.json").write_text(json.dumps({{"fileCount": manifest["fileCount"]}}), encoding="utf-8")
"#,
    );
    std::fs::write(&script, body).unwrap();

    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 0;
    options.idle_timeout_ms = 4_500;
    options.outer_timeout_ms = 60_000;

    let t0 = std::time::Instant::now();
    let ev = run_delivery_probe(&options);
    let elapsed = t0.elapsed();
    let done_path = root.join("out/deliverable/manifest-done.json");
    let done: Value = std::fs::read_to_string(&done_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);
    eprintln!(
        "SLOW_MANIFEST_MEASURED elapsedMs={} marker={} fileCount={:?} mech={} reasonCode={:?}",
        elapsed.as_millis(),
        done_path.is_file(),
        done["fileCount"],
        ev.mechanical_status,
        ev.reason_code
    );
    assert_eq!(
        done["fileCount"].as_u64(),
        Some(12),
        "slow-but-progressing manifest run must finish naturally rather than be idle-killed: reason={:?} detail={:?} elapsed={elapsed:?}",
        ev.reason_code,
        ev.reason
    );
    assert_ne!(ev.reason_code.as_deref(), Some("probe_idle_timeout"));
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    assert!(elapsed >= std::time::Duration::from_millis(10_000));
    let progress = std::fs::read_to_string(root.join("out/deliverable/_probe_progress.jsonl"))
        .expect("driver startup and manifest heartbeats must be preserved");
    assert!(progress.contains("slow_manifest:driver_started"));
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn real_browser_evidence_query_step_heartbeats_survive_scaled_idle_and_verify_window_and_report() {
    // Part 1: deterministic scaled-idle boundary check of real run_evidence_state + load_page.
    // Delays live at the Playwright IPC boundary (local sleeps, ~10ms jitter); each single step
    // is <=2.5s under a 3.3s scaled idle window while concatenated steps without heartbeats would
    // exceed it. Heartbeats must land in the real _PROGRESS_PATH file on disk.
    let py_root = temp_root("evidence-boundary-driver");
    let py_site = py_root.join("site");
    std::fs::create_dir_all(&py_site).unwrap();
    std::fs::write(py_site.join("index.html"), b"<html>driver-site</html>").unwrap();
    let real_script_lit = serde_json::to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/resources/delivery_probe.py"
    ))
    .unwrap();
    let mut ev_driver = format!("REAL_SCRIPT = {real_script_lit}\n");
    ev_driver.push_str(
        r#"
import importlib.util, json, sys, time
from pathlib import Path
MOD = None
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
case_dir = out / slug
case_dir.mkdir(parents=True, exist_ok=True)
progress = case_dir / "_probe_progress.jsonl"
progress.write_text(json.dumps({"ms": 0, "stage": "driver_started"}) + "\n", encoding="utf-8")
spec = importlib.util.spec_from_file_location("real_dp", REAL_SCRIPT)
MOD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MOD)
MOD._PROGRESS_PATH = progress

class FakePage:
    def __init__(self):
        self.url = "about:blank"
    def on(self, event, handler):
        pass
    def set_default_timeout(self, ms):
        pass
    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        time.sleep(1.6)
        return None
    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000.0)
    def evaluate(self, expr, arg=None):
        time.sleep(0.15)
        if expr == MOD.SNAPSHOT_JS:
            return {"canvases": [], "images": [], "hud": [], "viewport": {"width": 960, "height": 600}}
        return False
    def screenshot(self, path=None, **kwargs):
        time.sleep(0.15)
        MOD.Image.new("RGB", (320, 200), (30, 60, 90)).save(path)

class FakeCtx:
    def new_page(self):
        return FakePage()
    def add_init_script(self, s):
        pass
    def route(self, pat, fn):
        pass
    def close(self):
        time.sleep(0.1)

class FakeBrowser:
    def new_context(self, **kwargs):
        return FakeCtx()

shots_dir = case_dir / "screenshots"
shots_dir.mkdir(parents=True, exist_ok=True)
default_shot = shots_dir / "default-before.png"
MOD.Image.new("RGB", (320, 200), (20, 40, 60)).save(default_shot)
MOD.note_progress("driver:before_evidence_call")
res = MOD.run_evidence_state(FakeBrowser(), "http://127.0.0.1:9", "index.html", "ev=1", (960, 600), shots_dir, default_shot, {"canvases": [], "hud": []})
(case_dir / "ev-run-done.json").write_text(json.dumps({"query": res.get("query")}), encoding="utf-8")
"#,
    );
    let ev_script = py_root.join("ev_driver.py");
    std::fs::write(&ev_script, ev_driver).unwrap();
    let python = working_python().expect("python interpreter available");
    let mut ev_opts = DeliveryProbeOptions::new(&py_site, py_root.join("out"));
    ev_opts.python = Some(PathBuf::from(&python));
    ev_opts.script_override = Some(ev_script);
    ev_opts.timeout_ms = 0;
    ev_opts.idle_timeout_ms = 3_300;
    ev_opts.outer_timeout_ms = 60_000;
    let ev_boundary = run_delivery_probe(&ev_opts);
    let ev_done = py_root.join("out/deliverable/ev-run-done.json");
    let ev_hb = std::fs::read_to_string(py_root.join("out/deliverable/_probe_progress.jsonl"))
        .unwrap_or_default();
    eprintln!(
        "EV_BOUNDARY_DRIVER_MEASURED doneExists={} mech={} reasonCode={:?} hbHasWait={} hbHasDiff={}",
        ev_done.is_file(), ev_boundary.mechanical_status, ev_boundary.reason_code,
        ev_hb.contains("evidence_state:wait_done"), ev_hb.contains("evidence_state:diff_done")
    );
    assert!(
        ev_done.is_file(),
        "run_evidence_state must complete naturally without idle kill: reason={:?} detail={:?}",
        ev_boundary.reason_code,
        ev_boundary.reason
    );
    assert_eq!(ev_boundary.reason_code.as_deref(), Some("result_missing"));
    assert!(
        ev_hb.contains("evidence_state:wait_done") && ev_hb.contains("evidence_state:diff_done"),
        "step heartbeats must land on _PROGRESS_PATH on disk"
    );
    let _ = std::fs::remove_dir_all(py_root);

    // Part 2: real system/browser run of the full probe with evidence_query under the production
    // idle window. Deterministic scaled-idle RED coverage stays in Part 1 and the file_offline
    // counterexample; this end-to-end run must tolerate a recoverable 15s browser sub-step.
    let root = temp_root("evidence-query-heartbeat");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(
        site.join("index.html"),
        r##"<!doctype html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#101820">
<canvas id="c" style="width:100vw;height:100vh;display:block"></canvas>
<script>
const c = document.getElementById('c'), ctx = c.getContext('2d');
if (location.search.includes('ev=1')) {
  const until = performance.now() + 1200;
  while (performance.now() < until) {}
}
function resize() { c.width = innerWidth; c.height = innerHeight; }
window.addEventListener('resize', resize); resize();
let t = 0;
function draw() {
  t += 0.05;
  ctx.fillStyle = '#182848'; ctx.fillRect(0, 0, c.width, c.height);
  ctx.fillStyle = '#80e0ff'; ctx.fillRect(30 + (t * 80) % (Math.max(60, c.width - 120)), 40, 80, 80);
  ctx.fillStyle = '#ffd060'; ctx.fillRect(50, 90, 70, 70);
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script></body></html>"##,
    )
    .unwrap();

    let mut options = fast_real_options(&site, &root.join("out"));
    options.viewport = (960, 600);
    options.timeout_ms = 0;
    options.idle_timeout_ms = DEFAULT_PROBE_IDLE_TIMEOUT_MS;
    options.outer_timeout_ms = 180_000;
    options.evidence_query = Some("ev=1".to_string());
    options.first_frame_timeout_ms = 10_000;

    let t0 = std::time::Instant::now();
    let ev = run_delivery_probe(&options);
    let elapsed = t0.elapsed();
    eprintln!(
        "EVIDENCE_QUERY_SCALED_MEASURED elapsedMs={} browserOk={} mech={} reasonCode={:?}",
        elapsed.as_millis(),
        ev.browser_evidence_available,
        ev.mechanical_status,
        ev.reason_code
    );
    assert!(
        ev.browser_evidence_available,
        "real browser evidence-query run must complete result.json: reasonCode={:?} reason={:?} elapsed={elapsed:?}",
        ev.reason_code, ev.reason
    );
    assert!(
        ev.reason_code.is_none(),
        "completed run has no abort reason code: {:?}",
        ev.reason_code
    );
    assert_eq!(ev.quality_verdict, "unverified");
    assert_ne!(cli_exit_code(&ev), 0);

    let result_path = PathBuf::from(ev.result_json_path.as_deref().unwrap());
    let raw = read_raw_result(&ev);
    assert_eq!(raw["evidenceState"]["query"].as_str(), Some("ev=1"));
    assert!(raw["evidenceState"]["url"]
        .as_str()
        .unwrap_or("")
        .contains("ev=1"));
    assert!(
        result_path
            .parent()
            .unwrap()
            .join("screenshots/evidence-state.png")
            .is_file(),
        "evidence-state screenshot must be on disk"
    );
    assert_eq!(
        raw["environment"]["totalBudgetApplied"].as_bool(),
        Some(false)
    );
    assert_eq!(raw["coldStart"]["budgetExhausted"].as_bool(), Some(false));
    assert_eq!(
        raw["probeErrors"].as_array().map(Vec::is_empty),
        Some(true),
        "no skipped/failed stage errors: {:?}",
        raw["probeErrors"]
    );
    for key in ["mobile", "subpath", "fileProtocol"] {
        assert!(
            raw["deployment"][key].get("skipped").is_none(),
            "stage {key} must never be budget-skipped: {}",
            raw["deployment"][key]
        );
    }

    let cold_pos = ev
        .checks
        .iter()
        .position(|c| c.id == "cold_start")
        .expect("cold_start check");
    assert!(
        ev.checks.iter().take(12).any(|c| c.id == "cold_start"),
        "cold_start must be within first 12 checks on real browser run: cold_pos={cold_pos}"
    );
    let cold_summary = &ev.checks[cold_pos].summary;
    assert!(
        cold_summary.contains("paintMs(")
            && cold_summary.contains("budgetMs=")
            && cold_summary.contains("ms"),
        "cold_start summary carries real numeric fields: {cold_summary}"
    );
    if let Some(pause_pos) = ev.checks.iter().position(|c| c.id == "pause_resume") {
        assert!(
            cold_pos < pause_pos,
            "cold_start ({cold_pos}) must precede risk unverified pause_resume ({pause_pos})"
        );
    }

    let report_text =
        std::fs::read_to_string(result_path.parent().unwrap().join("report.md")).unwrap();
    assert!(
        !report_text.contains("预算不足"),
        "report.md must not claim budget-shortage skips"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn python_probe_has_no_dead_budget_deadline_params_or_stale_budget_report_text() {
    let v = run_probe_module_json(
        r#"
import ast, importlib.util, inspect, json, sys
spec = importlib.util.spec_from_file_location("dp", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
names = ["wait_for_canvas_paint", "run_pause_resume", "load_only", "_wait_viewport_settled", "run_viewport_cycle"]
bad_params = {}
for fn_name in names:
    params = list(inspect.signature(getattr(m, fn_name)).parameters.keys())
    found = [p for p in params if p in ("deadline_mono", "budget_deadline_mono")]
    if found:
        bad_params[fn_name] = found
skipped_gets = []
tree = ast.parse(inspect.getsource(m.build_checks))
for node in ast.walk(tree):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "skipped":
            skipped_gets.append(node.lineno)
report_src = inspect.getsource(m.write_report)
print(json.dumps({
    "badParams": bad_params,
    "skippedGetsCount": len(skipped_gets),
    "reportMentionsBudgetInsufficient": ("预算不足" in report_src),
}))
"#,
    );
    assert_eq!(
        v["badParams"],
        json!({}),
        "dead deadline_mono params must be removed: {v}"
    );
    assert_eq!(
        v["skippedGetsCount"].as_u64(),
        Some(0),
        "build_checks must not keep dead stage-skipped readers: {v}"
    );
    assert_eq!(
        v["reportMentionsBudgetInsufficient"].as_bool(),
        Some(false),
        "report.md must not mention budget-shortage skips: {v}"
    );
}

#[test]
fn file_offline_loop_substep_heartbeats_prevent_scaled_idle_false_kill() {
    // Reproduces the exact main-controller failure locus: run_file_offline loop previously had
    // ONE heartbeat per loop iteration spanning evaluate(overlay) + screenshot + PIL + sleep(0.5s).
    // Boundary-injected deterministic delays d=1.0s per sub-step give:
    //   - after fix (per-sub-step heartbeats): heartbeat gaps <= ~1.05s under 1.75s scaled idle (>0.7s margin)
    //   - before fix (loop-top heartbeat only): gap ~1.0+1.0+0.5 = 2.5s > 1.75s (idle kills at ~1.8s, well before 2.5s)
    // Local sleeps have ~10ms jitter, so these margins are deterministic (unlike a 4.2s fuse over a
    // 65s real multi-process browser run subject to multi-second OS stalls).
    let python = working_python().expect("python interpreter available");
    let root = temp_root("file-offline-substeps");
    let site = root.join("site");
    std::fs::create_dir_all(&site).unwrap();
    std::fs::write(site.join("index.html"), b"<html>file-offline-driver</html>").unwrap();
    let real_script_lit = serde_json::to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/resources/delivery_probe.py"
    ))
    .unwrap();
    let mut driver = format!("REAL_SCRIPT = {real_script_lit}\n");
    driver.push_str(
        r#"
import importlib.util, json, sys, time
from pathlib import Path
out = Path(sys.argv[sys.argv.index("--out") + 1])
slug = sys.argv[sys.argv.index("--slug") + 1]
case_dir = out / slug
case_dir.mkdir(parents=True, exist_ok=True)
progress = case_dir / "_probe_progress.jsonl"
progress.write_text(json.dumps({"ms": 0, "stage": "driver_started"}) + "\n", encoding="utf-8")
spec = importlib.util.spec_from_file_location("real_dp", REAL_SCRIPT)
MOD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MOD)
MOD._PROGRESS_PATH = progress

class FakePage:
    def __init__(self):
        self.url = "about:blank"
    def on(self, event, handler):
        pass
    def set_default_timeout(self, ms):
        pass
    def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        time.sleep(0.2)
        return None
    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000.0)
    def evaluate(self, expr, arg=None):
        if expr == MOD.SNAPSHOT_JS:
            time.sleep(0.15)
            return {
                "canvases": [], "images": [], "hud": [], "textBlocks": [],
                "loading": {"active": False, "overlayVisible": False, "progressPercent": None},
                "errorUi": {"visible": False, "messages": []},
                "bodyTextChars": 10, "viewport": {"width": 960, "height": 600},
                "scroll": {"horizontalOverflow": False}, "overflow": {"count": 0, "top": []},
                "buttons": [], "dialogs": [],
            }
        time.sleep(1.0)
        return False
    def screenshot(self, path=None, **kwargs):
        time.sleep(1.0)
        size = (480, 300) if kwargs.get("clip") else (960, 600)
        MOD.Image.new("RGB", size, (20, 30, 40)).save(path)

class FakeCtx:
    def set_offline(self, v):
        pass
    def add_init_script(self, s):
        pass
    def new_page(self):
        return FakePage()
    def route(self, pat, fn):
        pass
    def close(self):
        time.sleep(0.15)

class FakeBrowser:
    def new_context(self, **kwargs):
        return FakeCtx()

shot = case_dir / "screenshots" / "file-protocol-offline.png"
shot.parent.mkdir(parents=True, exist_ok=True)
res = MOD.run_file_offline(FakeBrowser(), "file:///fake/index.html", (960, 600), shot, 5000)
(case_dir / "file-run-done.json").write_text(json.dumps({"strictOffline": res.get("strictOffline")}), encoding="utf-8")
"#,
    );
    let script = root.join("file_offline_driver.py");
    std::fs::write(&script, driver).unwrap();
    let mut options = DeliveryProbeOptions::new(&site, root.join("out"));
    options.python = Some(PathBuf::from(python));
    options.script_override = Some(script);
    options.timeout_ms = 0;
    options.idle_timeout_ms = 1_750;
    options.outer_timeout_ms = 60_000;

    let t0 = std::time::Instant::now();
    let ev = run_delivery_probe(&options);
    let elapsed = t0.elapsed();
    let done = root.join("out/deliverable/file-run-done.json");
    let hb = std::fs::read_to_string(root.join("out/deliverable/_probe_progress.jsonl"))
        .unwrap_or_default();
    eprintln!(
        "FILE_OFFLINE_SUBSTEP_MEASURED elapsedMs={} doneExists={} mech={} reasonCode={:?} hasShotHb={} hasGotoHb={}",
        elapsed.as_millis(), done.is_file(), ev.mechanical_status, ev.reason_code,
        hb.contains("file_offline:shot_measured"), hb.contains("file_offline:goto_done")
    );
    assert!(
        done.is_file(),
        "file_offline loop progressing at each real sub-step must finish naturally, not hit probe_idle_timeout: reasonCode={:?} detail={:?} elapsed={elapsed:?}",
        ev.reason_code, ev.reason
    );
    assert_ne!(ev.reason_code.as_deref(), Some("probe_idle_timeout"));
    assert_eq!(ev.reason_code.as_deref(), Some("result_missing"));
    assert_eq!(ev.mechanical_status, MECHANICAL_UNVERIFIED);
    assert_eq!(cli_exit_code(&ev), EXIT_UNAVAILABLE);
    assert!(
        elapsed >= std::time::Duration::from_millis(4_000),
        "run must really execute its loop budget, not shortcut"
    );
    assert!(
        hb.contains("file_offline:goto_done")
            && hb.contains("file_offline:shot_measured")
            && hb.contains("file_offline:after_sleep"),
        "sub-step heartbeats must land on _PROGRESS_PATH file on disk"
    );
    let _ = std::fs::remove_dir_all(root);
}
