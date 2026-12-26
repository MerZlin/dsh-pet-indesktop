//! Browser verification inside the workspace fence (`outside_workspace == false`).
//!
//! Verifies the two already-supported launch paths (browser binary in `program` for direct
//! flags; Playwright `channel` resolution from a workspace script with no outside path literal
//! in `args`) and pins that outside paths in `args`, outside `cwd`, unknown external exe
//! arguments and nonexistent `program` paths still do not run. Also checks that the refusal
//! text guides the model to those supported paths instead of "bring into the workspace".
#![cfg(windows)]

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, ErrorClass, Identity};
use pet_tools::ExecRun;

static NEXT_OPERATION: AtomicU64 = AtomicU64::new(1);

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    localappdata: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-exec-browser-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        let localappdata = root.join("localappdata");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::create_dir_all(localappdata.join("ms-playwright")).expect("empty browser cache");
        std::fs::write(workspace.join("page.html"), r#"<!doctype html><html><body><h1 id="t">browser-ok</h1><canvas id="c" width="8" height="8"></canvas><script>const c=document.getElementById('c');const g=c.getContext('2d');g.fillStyle='#ff8800';g.fillRect(0,0,8,8);</script></body></html>"#).expect("page.html");
        Fixture {
            root,
            workspace,
            localappdata,
        }
    }

    fn ctx(&self, operation_suffix: &str) -> ToolContext {
        let op = format!(
            "operation:browser-fence-{}-{}-{}",
            operation_suffix,
            std::process::id(),
            NEXT_OPERATION.fetch_add(1, Ordering::Relaxed)
        );
        ToolContext {
            identity: Identity::new(
                "profile:bf",
                "instance:bf",
                1,
                "backend:local-harness",
                "session:bf",
                "branch:bf",
            )
            .with_turn("turn:bf")
            .with_operation(&op),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn find_system_browser() -> Option<(&'static str, PathBuf)> {
    for key in ["ProgramFiles", "ProgramFiles(x86)"] {
        let Some(root) = std::env::var_os(key).map(PathBuf::from) else {
            continue;
        };
        for (channel, relative) in [
            ("chrome", "Google/Chrome/Application/chrome.exe"),
            ("msedge", "Microsoft/Edge/Application/msedge.exe"),
        ] {
            let candidate = root.join(relative);
            if candidate.is_file() {
                return Some((channel, candidate));
            }
        }
    }
    None
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn envelope_text(execution: &pet_kernel::ports::ToolExecution) -> String {
    String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string()
}

#[tokio::test]
async fn v13_literal_outside_browser_arg_is_refused_with_supported_launch_guidance() {
    let fixture = Fixture::new("v13-literal");
    let chrome_literal = fixture
        .localappdata
        .join("ms-playwright/chromium-1148/chrome-win/chrome.exe");
    let script = format!(
        "const {{chromium}}=require('playwright'); chromium.launch({{executablePath: {:?}}}).then(b=>b.close());",
        chrome_literal.to_string_lossy()
    );
    let args = vec!["-e".to_string(), script];
    let ctx = fixture.ctx("literal");
    let error = ExecRun
        .prepare(&json!({"program": "node", "args": args}), &ctx)
        .expect_err("literal outside chrome.exe in args must stay refused in fence tier");
    assert_eq!(error.class, ErrorClass::InvalidInput);
    assert!(error.message.contains("outside the workspace"));
    assert!(
        error.message.contains("program"),
        "refusal must point at the program field for running installed binaries: {}",
        error.message
    );
    assert!(
        error.message.contains("channel") && error.message.contains("msedge"),
        "refusal must name Playwright chrome/msedge channels for browser tests: {}",
        error.message
    );
    assert!(
        !error
            .message
            .contains("bring the file into the workspace first"),
        "refusal must not push model to copy/download outside binaries into workspace: {}",
        error.message
    );
}

#[tokio::test]
async fn system_browser_path_in_program_field_is_verifiable_without_fence_change() {
    let Some((channel, exe)) = find_system_browser() else {
        eprintln!("SKIP: no system Chrome/Edge installed under ProgramFiles");
        return;
    };
    let fixture = Fixture::new("program-browser");
    let ctx = fixture.ctx("program-version");
    let prepared = ExecRun
        .prepare(
            &json!({"program": display(&exe), "args": ["--version"], "timeoutMs": 30000}),
            &ctx,
        )
        .expect("system browser executable path in program field is allowed by argument fence");
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    let text = envelope_text(&execution);
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let marker = if channel == "chrome" {
        "Chrome"
    } else {
        "Edge"
    };
    assert!(
        text.contains(marker),
        "real system browser must print its version via program field, got: {text}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn workspace_script_playwright_channel_launches_real_browser_under_redirected_localappdata() {
    let Some((channel, _)) = find_system_browser() else {
        eprintln!("SKIP: no system Chrome/Edge installed under ProgramFiles");
        return;
    };
    let fixture = Fixture::new("playwright-channel");
    let redirected_local = display(&fixture.localappdata);
    let script = format!(
        r##"import json, os, pathlib
os.environ["LOCALAPPDATA"] = {redirected}
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(channel={channel}, headless=True)
    page = b.new_page()
    page.goto(pathlib.Path("page.html").resolve().as_uri())
    title = page.inner_text("#t")
    pixel = page.evaluate("""() => {{ const d = document.getElementById('c').getContext('2d').getImageData(2,2,1,1).data; return [d[0], d[1], d[2]]; }}""")
    assert title == "browser-ok", title
    assert pixel == [255, 136, 0], pixel
    info = {{"ok": True, "channel": {channel}, "version": b.version, "pixel": pixel}}
    pathlib.Path("browser-result.json").write_text(json.dumps(info), encoding="utf-8")
    print("BROWSER-VERIFY-OK " + json.dumps(info))
    b.close()
"##,
        redirected = serde_json::to_string(&redirected_local).expect("json path"),
        channel = serde_json::to_string(channel).expect("json channel"),
    );
    std::fs::write(fixture.workspace.join("verify_browser.py"), script).expect("script write");

    let ctx = fixture.ctx("playwright-channel");
    let prepared = ExecRun
        .prepare(
            &json!({
                "program": "python",
                "args": ["verify_browser.py"],
                "timeoutMs": 90000,
            }),
            &ctx,
        )
        .expect("workspace script arg list has no outside path so fence admits it");
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "real browser verification via Playwright channel must succeed: {execution:?} {}",
        envelope_text(&execution)
    );
    let text = envelope_text(&execution);
    assert!(text.contains("BROWSER-VERIFY-OK"), "stdout missing: {text}");
    let saved: Value = serde_json::from_str(
        &std::fs::read_to_string(fixture.workspace.join("browser-result.json"))
            .expect("browser-result.json written"),
    )
    .expect("result json valid");
    assert_eq!(saved["ok"], json!(true));
    assert!(saved["version"].as_str().is_some_and(|v| !v.is_empty()));
}

#[tokio::test]
async fn unknown_external_exe_outside_paths_cwd_and_missing_program_still_do_not_run() {
    let fixture = Fixture::new("negative-cases");
    let fake_exe = fixture.localappdata.join("unknown-tool.exe");
    std::fs::write(&fake_exe, b"MZ-not-a-real-binary").expect("fake exe file");

    // 1. Unknown external exe path in args: refused at prepare.
    let err = ExecRun
        .prepare(
            &json!({"program": "node", "args": [display(&fake_exe)]}),
            &fixture.ctx("unk-args"),
        )
        .expect_err("outside exe path in args must be refused");
    assert_eq!(err.class, ErrorClass::InvalidInput);

    // 2. Outside file path in args: refused at prepare.
    let outside_secret = fixture.localappdata.join("secret.txt");
    std::fs::write(&outside_secret, b"CANARY-OUTSIDE-SECRET").expect("secret");
    let err = ExecRun
        .prepare(
            &json!({"program": "cmd.exe", "args": ["/d", "/c", "type", display(&outside_secret)]}),
            &fixture.ctx("secret-args"),
        )
        .expect_err("outside secret path in args must be refused");
    assert_eq!(err.class, ErrorClass::InvalidInput);

    // 3. Even a tampered PreparedCall whose args were swapped after prepare is refused at
    //    the execute seam before spawning anything.
    let ctx = fixture.ctx("tampered-exec");
    let mut tampered = ExecRun
        .prepare(
            &json!({"program": "cmd.exe", "args": ["/d", "/c", "echo", "allowed"]}),
            &ctx,
        )
        .expect("benign command prepares");
    let marker = fixture.localappdata.join("SHOULD-NEVER-EXIST.txt");
    tampered.arguments = json!({
        "program": "cmd.exe",
        "args": ["/d", "/c", "echo pwned >", display(&marker)],
    });
    let execution = ExecRun.execute(&tampered, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        Outcome::NotStarted,
        "execute must re-check outside paths and not start process: {execution:?}"
    );
    assert!(!marker.exists(), "tampered outside write must never run");

    // 4. Outside cwd refused.
    assert!(ExecRun
        .prepare(
            &json!({"program": "node", "args": ["-v"], "cwd": display(&fixture.localappdata)}),
            &fixture.ctx("outside-cwd"),
        )
        .is_err());

    // 5. Nonexistent external program path: unresolved and execute refuses with NotStarted.
    let missing_exe = fixture.localappdata.join("does-not-exist.exe");
    let ctx = fixture.ctx("missing-program");
    let prepared = ExecRun
        .prepare(
            &json!({"program": display(&missing_exe), "args": ["--version"]}),
            &ctx,
        )
        .expect("args name nothing outside workspace, program path is not an args entry");
    assert!(prepared
        .exec
        .as_ref()
        .and_then(|exec| exec.resolved_executable.as_ref())
        .is_none());
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::NotStarted);
    assert_eq!(execution.error_class, Some(ErrorClass::NotFound));
}
