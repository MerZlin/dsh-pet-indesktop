//! A `serve --stdio` process lives exactly as long as its connection.
//!
//! The stdio endpoint reads frames from a blocking stdin read on a thread tokio
//! cannot cancel. `Runtime::drop` waits for that thread, so a serve process used to
//! stay alive **after its connection had already ended**, for as long as the peer
//! kept its end of the pipe open (measured on the packaged binary: still alive 40 s
//! after the post-handshake idle close; `exit 0` in 51 ms once stdin was closed). A
//! stale process like that holds the store lease and refuses the next instance as
//! "already running" — the product reports it as a live-but-unusable harness.
//!
//! The condition is "the frame loop breaks **while a stdin read is pending**", so it
//! is not specific to one timeout: every idle window (`helloTimeoutMs` before hello,
//! `partialFrameTimeoutMs` after it) breaks exactly like that. The handshake window
//! is used here (5 s instead of 30 s) because the mechanism is identical and the
//! post-handshake window is already covered end to end by the product's own gate; the
//! 40 s production measurement is recorded in `evidence/45/D4-PACKAGING-REAL-*.md`.
//!
//! A second case pins the adjacent path that never had this defect (a framing fault
//! ends the loop right after a completed read), so a future "fix" cannot make the
//! plain framing path wait for a shutdown that never comes.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-stdio-life-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// The minimal scripted backend this process needs in order to start.
///
/// A launch must name a model backend (A11): a `serve` that names neither `--provider` nor
/// `--script` is refused instead of starting on a placeholder turn. These two cases are about the
/// stdio **lifecycle** — when the process exits — so nothing here runs a turn, and the script is
/// one turn that is never read. It states the scripted model's window itself, because a window is
/// a declared fact rather than a default the loop supplies.
fn script(root: &Path) -> PathBuf {
    let path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [{"text": "no model call is expected from this test"}],
    });
    std::fs::write(&path, serde_json::to_string_pretty(&body).expect("script")).expect("script");
    path
}

struct Served {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
}

impl Served {
    fn start(root: &Path) -> Self {
        let mut child = Command::new(binary())
            .arg("serve")
            .arg("--stdio")
            .arg("--root")
            .arg(root.join("store"))
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--script")
            .arg(script(root))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn pet-harness serve --stdio");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = BufReader::new(child.stdout.take().expect("stdout"));
        Served {
            child,
            stdin: Some(stdin),
            stdout,
        }
    }

    fn send(&mut self, line: &str) {
        let stdin = self.stdin.as_mut().expect("stdin is still open");
        stdin.write_all(line.as_bytes()).expect("write frame");
        if !line.ends_with('\n') {
            stdin.write_all(b"\n").expect("write newline");
        }
        stdin.flush().expect("flush frame");
    }

    fn next_frame(&mut self) -> Value {
        let mut line = String::new();
        self.stdout.read_line(&mut line).expect("read frame");
        serde_json::from_str(line.trim()).unwrap_or_else(|error| {
            panic!("frame is not JSON ({error}): {line:?}");
        })
    }

    /// `Some(code)` when the process exited within the budget, `None` when it did not.
    fn wait_for_exit(&mut self, budget: Duration) -> Option<Option<i32>> {
        let deadline = Instant::now() + budget;
        loop {
            match self.child.try_wait().expect("try_wait") {
                Some(status) => return Some(status.code()),
                None if Instant::now() >= deadline => return None,
                None => std::thread::sleep(Duration::from_millis(25)),
            }
        }
    }
}

impl Drop for Served {
    fn drop(&mut self) {
        // A red run must not leave a process behind holding the store lease for the
        // rest of the suite.
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn hello_frame() -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "clientKind": "test",
            "clientVersion": "serve-stdio-lifecycle",
            "features": [],
            "expectInstance": null,
            "endpointToken": null,
            "transport": {"kind": "stdio"},
        },
    })
}

#[test]
fn a_stdio_serve_process_exits_after_an_idle_frame_window() {
    let root = temp_root("idle");
    let mut served = Served::start(&root);

    // No hello at all: the connection is reaped by `helloTimeoutMs` (5 s, contract
    // §9.1) with a stdin read pending. stdin stays open — the peer is not leaving.
    let fault = served.next_frame();
    assert_eq!(fault["id"], Value::Null, "{fault}");
    assert_eq!(
        fault["error"]["data"]["framingCode"], "framing_incomplete",
        "an idle window is the F8 condition: {fault}"
    );

    let exit = served.wait_for_exit(Duration::from_secs(15));
    let code = exit.unwrap_or_else(|| {
        panic!(
            "serve --stdio did not exit after its connection ended while stdin stayed \
             open; it keeps the store lease and refuses the next instance"
        )
    });
    assert_eq!(
        code,
        Some(0),
        "a connection that ended cleanly is not a serve failure"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_framing_fault_still_exits_the_process_without_waiting_for_stdin() {
    let root = temp_root("fault");
    let mut served = Served::start(&root);

    served.send(&hello_frame().to_string());
    let hello = served.next_frame();
    assert_eq!(
        hello["result"]["kind"], "hello",
        "the handshake must complete before the fault: {hello}"
    );

    // F7: a terminated line that is not JSON is one `-32700` with `id: null`, then
    // the connection closes.
    served.send("{not json");
    let fault = served.next_frame();
    assert_eq!(fault["id"], Value::Null, "{fault}");
    assert_eq!(fault["error"]["code"], -32700, "{fault}");

    let code = served
        .wait_for_exit(Duration::from_secs(15))
        .expect("serve --stdio must exit after a framing fault");
    assert_eq!(code, Some(0));

    let _ = std::fs::remove_dir_all(&root);
}
