//! What a launch says when it has no model to talk to, and what `--auth-mode none` really does
//! on the wire (A11, D4.5 local-auth).
//!
//! Two claims, both about the **process** rather than about a function:
//!
//! 1. A11: a launch that names neither `--provider` nor `--script` must exit non-zero and name
//!    both flags. Before this it started anyway, on a stub whose only turn answered "the
//!    harness has no script configured" — a process that accepts work, opens a store and writes
//!    events while being unable to produce a single answer. The stdout is checked too: the
//!    placeholder sentence must not appear anywhere, so "it still starts, it just complains"
//!    cannot pass this test.
//! 2. `--auth-mode none` reaches the wire. The real binary is started against a loopback
//!    endpoint with `OPENAI_API_KEY` set in its environment, and the `/models` request it makes
//!    is captured: with `none` it carries no `Authorization` header at all — the key in the
//!    environment is not sent, and it is not turned into a refusal either.
//! 3. A stated `--auth-mode` with no value is refused, not rounded to `bearer`: the parser
//!    cannot tell that input apart from "no flag at all", so the launch path has to.
//!
//! Nothing here reaches the network: the endpoint is a `TcpListener` on `127.0.0.1`, and the
//! only other processes are this test binary's own `pet-harness`.

use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

use serde_json::json;

/// Generous: a cold Windows process has to start a runtime before the first request.
const TIMEOUT: Duration = Duration::from_secs(30);

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-no-backend-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// Runs one `serve` invocation that is expected to be **refused**, and answers
/// `(exit code, stdout, stderr)`.
///
/// `--stdio` with a piped stdin that is never written: the refusal has to come from the launch
/// itself, before anything could be served, which is exactly the claim.
fn refused_launch(root: &Path, extra: &[&str]) -> (Option<i32>, String, String) {
    let profile = format!(
        "profile:no-backend-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let mut command = Command::new(binary());
    command
        .arg("serve")
        .arg("--stdio")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(profile);
    for argument in extra {
        command.arg(argument);
    }
    let output = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("run pet-harness serve");
    (
        output.status.code(),
        String::from_utf8_lossy(&output.stdout).to_string(),
        String::from_utf8_lossy(&output.stderr).to_string(),
    )
}

#[test]
fn a_launch_with_neither_provider_nor_script_is_refused() {
    let root = temp_root("a11");
    let (code, stdout, stderr) = refused_launch(&root, &[]);
    assert_eq!(
        code,
        Some(2),
        "a launch with no model backend must exit non-zero, got {code:?}: {stderr}"
    );
    assert!(
        stderr.contains("--script") && stderr.contains("--provider"),
        "the refusal has to name both flags that would have worked: {stderr}"
    );
    assert!(
        stderr.contains("no model backend"),
        "and it has to say what is missing in one sentence: {stderr}"
    );
    // The placeholder is gone, not merely complained about: the launch that used to answer
    // "the harness has no script configured" is the defect, so the sentence must not survive
    // in either stream — the stub's sentence travelled as a *turn's text*, i.e. on stdout.
    for (name, text) in [("stdout", &stdout), ("stderr", &stderr)] {
        assert!(
            !text.contains("no script configured"),
            "the scripted stub is what A11 removed, and {name} still says it: {text}"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_auth_mode_this_build_cannot_honour_is_refused_by_name() {
    let root = temp_root("auth-mode");
    // A misspelling is not rounded to the default: `bearer` for a typo sends the credential the
    // operator just said not to send.
    let (code, _stdout, stderr) = refused_launch(&root, &["--auth-mode", "nnoe"]);
    assert_eq!(code, Some(2), "{stderr}");
    assert!(
        stderr.contains("--auth-mode") && stderr.contains("bearer, none"),
        "the refusal names the flag and both spellings: {stderr}"
    );

    // The mode exists on the OpenAI-shaped adapters only, and saying so is better than a
    // launch that quietly drops the flag. This one fails on the mode, not on the missing key —
    // the message has to point at the mode.
    let (code, _stdout, stderr) = refused_launch(
        &root,
        &[
            "--provider",
            "anthropic",
            "--model",
            "some-model",
            "--auth-mode",
            "none",
        ],
    );
    assert_eq!(code, Some(2), "{stderr}");
    assert!(
        stderr.contains("--auth-mode none") && stderr.contains("--provider anthropic"),
        "the refusal names the launch it cannot honour: {stderr}"
    );

    // The flag with **no value** is the same class of refusal: `clap_lite` records it as a bare
    // flag, so a launch that answered `bearer` here would silently round a stated flag to the
    // default — the exact defect the strict parse exists to prevent. Both spellings of "no
    // value" are checked: at the end of argv, and right before another flag.
    for extra in [
        vec![
            "--provider",
            "openai",
            "--model",
            "some-model",
            "--auth-mode",
        ],
        vec![
            "--auth-mode",
            "--profile",
            "profile:after-auth-mode",
            "--provider",
            "openai",
            "--model",
            "some-model",
        ],
    ] {
        let (code, _stdout, stderr) = refused_launch(&root, &extra);
        assert_eq!(
            code,
            Some(2),
            "a valueless --auth-mode must not start: {stderr}"
        );
        assert!(
            stderr.contains("--auth-mode needs a value"),
            "the refusal names the flag and what it needs: {stderr}"
        );
        assert!(
            !stderr.contains("needs an API key"),
            "the launch must stop at the flag, not go looking for a key: {stderr}"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

/// One loopback endpoint that answers `GET /models` with a listing, and reports the request head
/// it received through a channel — so the test's barrier is *the request arriving*, not a sleep.
fn loopback_listing() -> (String, mpsc::Receiver<String>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let address = listener.local_addr().expect("local address");
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        let Ok((mut stream, _)) = listener.accept() else {
            return;
        };
        let mut reader = BufReader::new(stream.try_clone().expect("clone the socket"));
        let mut head = String::new();
        loop {
            let mut line = String::new();
            match reader.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let blank = line == "\r\n";
                    head.push_str(&line);
                    if blank {
                        break;
                    }
                }
            }
        }
        // A listing that declares this model's window and ceiling: the only thing the launch
        // asks discovery for.
        let body = json!({
            "object": "list",
            "data": [{"id": "local-model", "object": "model",
                      "context_window": 32768, "maxOutputTokens": 2048}],
        })
        .to_string();
        let response = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\
Connection: close\r\n\r\n{body}",
            body.len()
        );
        let _ = stream.write_all(response.as_bytes());
        let _ = stream.flush();
        let _ = sender.send(head.to_ascii_lowercase());
    });
    (format!("http://{address}"), receiver)
}

#[test]
fn a_none_launch_reads_no_key_and_sends_no_authorization_on_its_model_listing() {
    let root = temp_root("auth-none-launch");
    let (base_url, requests) = loopback_listing();
    let stderr_path = root.join("server.err");
    let profile = format!(
        "profile:auth-none-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let mut child: Child = Command::new(binary())
        .arg("serve")
        .arg("--stdio")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--provider")
        .arg("openai")
        .arg("--model")
        .arg("local-model")
        .arg("--base-url")
        .arg(&base_url)
        .arg("--auth-mode")
        .arg("none")
        // The point of the mode: a key the environment really holds must not travel. Set here
        // rather than relied on, so the case cannot pass because the variable was absent.
        .env("OPENAI_API_KEY", "sk-must-never-travel")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(&stderr_path).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness serve");

    let head = match requests.recv_timeout(TIMEOUT) {
        Ok(head) => head,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            let stderr = std::fs::read_to_string(&stderr_path).unwrap_or_default();
            panic!("the launch never asked /models ({error}): {stderr}");
        }
    };

    // The listing is the barrier for the wire fact. The stderr line is the operator's half and is
    // written just after it, so the process is watched until it says either of them rather than
    // being killed on a guess: a child's stderr is not a frame that can be awaited, so the wait is
    // bounded and stops the moment the sentence appears.
    let deadline = std::time::Instant::now() + TIMEOUT;
    let stderr = loop {
        let stderr = std::fs::read_to_string(&stderr_path).unwrap_or_default();
        if stderr.contains("auth none") || matches!(child.try_wait(), Ok(Some(_))) {
            break stderr;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the launch never stated the mode it is running in: {stderr}"
        );
        std::thread::sleep(Duration::from_millis(20));
    };
    let _ = child.kill();
    let _ = child.wait();

    assert!(
        head.starts_with("get /models"),
        "the first request is the model listing: {head}"
    );
    assert!(
        !head.contains("authorization"),
        "a `none` launch must not send any credential header — the key was in the environment \
         and was not sent:\n{head}"
    );
    assert!(
        stderr.contains("auth none"),
        "the launch states the mode it is running in, so the operator can see it: {stderr}"
    );
    assert!(
        !stderr.contains("needs an API key"),
        "a `none` launch does not demand a key: {stderr}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_none_launch_on_the_responses_wire_starts_with_no_key_at_all() {
    // The defect this pins: the Responses branch demanded a key before it looked at the mode,
    // so a `none` connection to a local Responses engine could not start at all. Nothing here
    // reaches the network — the Responses launch makes no discovery request, and the endpoint
    // named below is only a URL.
    let root = temp_root("responses-auth-none");
    let stderr_path = root.join("responses.err");
    let profile = format!(
        "profile:responses-none-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let mut child: Child = Command::new(binary())
        .arg("serve")
        .arg("--stdio")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--provider")
        .arg("responses")
        .arg("--model")
        .arg("local-model")
        .arg("--base-url")
        .arg("http://127.0.0.1:9/v1")
        .arg("--context-window")
        .arg("32768")
        .arg("--auth-mode")
        .arg("none")
        // Absent rather than empty: the mode must not need it, and a launch that read it would
        // find nothing to read.
        .env_remove("OPENAI_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(&stderr_path).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness serve");

    let deadline = std::time::Instant::now() + TIMEOUT;
    let stderr = loop {
        let stderr = std::fs::read_to_string(&stderr_path).unwrap_or_default();
        if stderr.contains("auth none") || matches!(child.try_wait(), Ok(Some(_))) {
            break stderr;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the Responses launch never stated the mode it is running in: {stderr}"
        );
        std::thread::sleep(Duration::from_millis(20));
    };
    let code = child
        .try_wait()
        .ok()
        .flatten()
        .and_then(|status| status.code());
    let _ = child.kill();
    let _ = child.wait();

    assert_eq!(
        code, None,
        "the launch must keep serving, not exit: {stderr}"
    );
    assert!(
        stderr.contains("auth none"),
        "the launch states the mode it is running in: {stderr}"
    );
    assert!(
        !stderr.contains("needs an API key"),
        "a `none` Responses launch does not demand a key: {stderr}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
