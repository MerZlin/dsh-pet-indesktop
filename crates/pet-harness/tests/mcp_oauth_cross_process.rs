//! MCP OAuth has to survive the process that started it.
//!
//! The failure this file exists for: `mcp authorize` used to read the callback URL from its own
//! stdin, so the browser round trip and the token exchange had to happen inside one process. A
//! user who closed the terminal, or whose shell could not stay in the foreground, got
//! "run authorize again" and a fresh `state` — the authorization they had just granted was
//! unreachable.
//!
//! What is asserted here, in the order the user meets it:
//!
//! * `authorize` prints the URL and **exits**; the pending `state`/PKCE verifier survive it in a
//!   file next to the token file, readable only by this account.
//! * a **separate** `callback` process — a different `Command`, started after `authorize` has
//!   already exited — finishes the exchange, and the `code_verifier` it sent is the same one that
//!   was committed to in the URL's `code_challenge` (a real PKCE binding, not just "some string").
//! * the verifier never appears in either process's stdout/stderr.
//! * the pending file is deleted once the token is written, and is kept when the write fails — so
//!   "no token" is never reported as success.
//! * a `state` that does not match, or one that has expired, is refused by the callback process.

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::Duration;

use sha2::{Digest, Sha256};

const ACCESS_TOKEN: &str = "CROSS_ACCESS";
const REFRESH_TOKEN: &str = "CROSS_REFRESH";
const AUTH_CODE: &str = "CROSS_CODE";

/// An authorization server plus the token endpoint, on loopback, that records every token POST.
struct Fixture {
    base: String,
    posts: Arc<Mutex<Vec<String>>>,
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

impl Fixture {
    fn start() -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let origin = base.clone();
        let posts: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let recorder = Arc::clone(&posts);
        let halt = Arc::clone(&stop);
        let worker = std::thread::spawn(move || {
            while !halt.load(Ordering::SeqCst) {
                let (mut stream, _) = match listener.accept() {
                    Ok(accepted) => accepted,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::sleep(Duration::from_millis(5));
                        continue;
                    }
                    Err(error) => panic!("fixture accept failed: {error}"),
                };
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(10)))
                    .unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                reader.read_line(&mut first).unwrap();
                let mut length = 0usize;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line == "\r\n" || line.is_empty() {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse().unwrap();
                    }
                }
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                let body = String::from_utf8_lossy(&body).to_string();
                let path = first.split_whitespace().nth(1).unwrap_or("").to_string();
                let (status, headers, payload) = match path.as_str() {
                    "/mcp" => (
                        401,
                        format!(
                            "WWW-Authenticate: Bearer resource_metadata=\"{origin}/metadata\"\r\n"
                        ),
                        json!({}),
                    ),
                    "/metadata" => (
                        200,
                        String::new(),
                        json!({"resource": format!("{origin}/mcp"), "authorization_servers": [origin.clone()]}),
                    ),
                    "/.well-known/oauth-authorization-server" => (
                        200,
                        String::new(),
                        json!({
                            "issuer": origin,
                            "authorization_endpoint": format!("{origin}/authorize"),
                            "token_endpoint": format!("{origin}/token"),
                            "code_challenge_methods_supported": ["S256"]
                        }),
                    ),
                    "/token" => {
                        recorder.lock().unwrap().push(body);
                        (
                            200,
                            String::new(),
                            json!({
                                "access_token": ACCESS_TOKEN,
                                "refresh_token": REFRESH_TOKEN,
                                "token_type": "Bearer",
                                "expires_in": 3600
                            }),
                        )
                    }
                    other => panic!("fixture received an unexpected request: {other}"),
                };
                let payload = payload.to_string();
                write!(
                    stream,
                    "HTTP/1.1 {status} Fixture\r\n{headers}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                    payload.len()
                )
                .unwrap();
            }
        });
        Fixture {
            base,
            posts,
            stop,
            worker: Some(worker),
        }
    }

    fn declaration(&self, token_file: &Path) -> String {
        json!({"mcp":{"servers":[{
            "serverId":"cross",
            "enabled":true,
            "transport":{
                "kind":"http",
                "url":format!("{}/mcp", self.base),
                "oauth":{
                    "clientId":"registered",
                    "redirectUri":"http://localhost:8765/callback",
                    "tokenFile":token_file
                }
            }
        }]}})
        .to_string()
    }

    fn token_posts(&self) -> Vec<String> {
        self.posts.lock().unwrap().clone()
    }

    fn finish(mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(worker) = self.worker.take() {
            worker.join().unwrap();
        }
    }
}

fn token_path(tag: &str) -> PathBuf {
    let root = std::env::var_os("USERPROFILE")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    root.join(format!(
        "pet-mcp-cross-{tag}-{}-{}.json",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ))
}

/// The pending file the two processes hand each other. Asking the library for the path keeps this
/// test about the hand-off rather than about a filename spelling.
fn pending_path(token_file: &Path) -> PathBuf {
    pet_harness::mcp_source::pending_path(token_file)
}

fn base64url(bytes: &[u8]) -> String {
    pet_kernel::base64::encode(bytes)
        .trim_end_matches('=')
        .replace('+', "-")
        .replace('/', "_")
}

fn query_param(url: &str, name: &str) -> String {
    url.split_once('?')
        .unwrap_or_else(|| panic!("authorization URL has no query: {url}"))
        .1
        .split('&')
        .find_map(|pair| match pair.split_once('=') {
            Some((key, value)) if key == name => Some(value.to_string()),
            _ => None,
        })
        .unwrap_or_else(|| panic!("authorization URL lacks {name}: {url}"))
}

fn form_param(body: &str, name: &str) -> Option<String> {
    body.split('&').find_map(|pair| match pair.split_once('=') {
        Some((key, value)) if key == name => Some(value.to_string()),
        _ => None,
    })
}

fn run_authorize(declaration: &str) -> (String, String, bool) {
    let output = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "authorize", "--server", "cross"])
        .env(pet_tools::HOST_TOOLS_ENV, declaration)
        // The whole point: this process has no callback to read. If authorize waits for one it is
        // still the single-process flow wearing a different name.
        .stdin(Stdio::null())
        .output()
        .unwrap();
    (
        String::from_utf8_lossy(&output.stdout).to_string(),
        String::from_utf8_lossy(&output.stderr).to_string(),
        output.status.success(),
    )
}

fn authorization_url(stdout: &str) -> String {
    stdout
        .lines()
        .map(str::trim)
        .find(|line| line.starts_with("http"))
        .unwrap_or_else(|| panic!("authorize printed no authorization URL:\n{stdout}"))
        .to_string()
}

fn run_callback(declaration: &str, callback: &str) -> (String, String, Option<i32>) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "callback", "--server", "cross"])
        .env(pet_tools::HOST_TOOLS_ENV, declaration)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    writeln!(child.stdin.take().unwrap(), "{callback}").unwrap();
    let output = child.wait_with_output().unwrap();
    (
        String::from_utf8_lossy(&output.stdout).to_string(),
        String::from_utf8_lossy(&output.stderr).to_string(),
        output.status.code(),
    )
}

fn read_pending(path: &Path) -> Value {
    let bytes = std::fs::read(path)
        .unwrap_or_else(|error| panic!("pending file {} unreadable: {error}", path.display()));
    serde_json::from_slice(&bytes).expect("pending file is JSON")
}

#[test]
fn authorize_exits_and_a_second_process_finishes_the_exchange() {
    let fixture = Fixture::start();
    let token_file = token_path("ok");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    let (auth_out, auth_err, ok) = run_authorize(&declaration);
    assert!(
        ok,
        "authorize failed:\nstdout: {auth_out}\nstderr: {auth_err}"
    );
    let url = authorization_url(&auth_out);
    let state = query_param(&url, "state");
    let challenge = query_param(&url, "code_challenge");

    // The verifier is on disk next to the token file, never on the terminal.
    assert!(
        pending.exists(),
        "authorize left no pending state at {}",
        pending.display()
    );
    let pending_doc = read_pending(&pending);
    let verifier = pending_doc["codeVerifier"]
        .as_str()
        .expect("pending state carries the PKCE verifier")
        .to_string();
    assert_eq!(pending_doc["state"].as_str(), Some(state.as_str()));
    assert_eq!(pending_doc["clientId"].as_str(), Some("registered"));
    for printed in [&auth_out, &auth_err] {
        assert!(
            !printed.contains(&verifier),
            "authorize printed the PKCE verifier:\n{printed}"
        );
    }
    assert!(
        !token_file.exists(),
        "authorize wrote a token before any callback"
    );

    // A different process, started after the first one has already exited.
    let callback = format!("http://localhost:8765/callback?code={AUTH_CODE}&state={state}");
    let (stdout, stderr, code) = run_callback(&declaration, &callback);
    assert_eq!(
        code,
        Some(0),
        "callback failed:\nstdout: {stdout}\nstderr: {stderr}"
    );
    assert!(
        stdout.contains("Authorization saved"),
        "callback did not report success:\n{stdout}"
    );
    for secret in [ACCESS_TOKEN, REFRESH_TOKEN, AUTH_CODE] {
        assert!(
            !stdout.contains(secret),
            "callback printed {secret}:\n{stdout}"
        );
        assert!(
            !stderr.contains(secret),
            "callback printed {secret}:\n{stderr}"
        );
    }
    assert!(
        !stdout.contains(&verifier),
        "callback printed the verifier:\n{stdout}"
    );
    assert!(
        !stderr.contains(&verifier),
        "callback printed the verifier:\n{stderr}"
    );

    // The token file the rest of the harness reads.
    let tokens: Value =
        serde_json::from_slice(&std::fs::read(&token_file).unwrap()).expect("token file is JSON");
    assert_eq!(tokens["access_token"].as_str(), Some(ACCESS_TOKEN));
    assert_eq!(tokens["refresh_token"].as_str(), Some(REFRESH_TOKEN));
    assert!(tokens["expires_at"].as_u64().is_some());
    assert!(
        !pending.exists(),
        "pending state survived a successful exchange"
    );

    // The exchange really used that verifier, and the URL really committed to it.
    assert_eq!(base64url(&Sha256::digest(verifier.as_bytes())), challenge);
    let posts = fixture.token_posts();
    let exchange = posts
        .iter()
        .find(|body| form_param(body, "grant_type").as_deref() == Some("authorization_code"))
        .unwrap_or_else(|| panic!("no authorization_code exchange was posted: {posts:?}"));
    assert_eq!(
        form_param(exchange, "code_verifier").as_deref(),
        Some(verifier.as_str())
    );
    assert_eq!(form_param(exchange, "code").as_deref(), Some(AUTH_CODE));
    assert_eq!(
        form_param(exchange, "client_id").as_deref(),
        Some("registered")
    );

    // And it is the file the client itself reads back: the exchange is only done if a turn can
    // use what was written.
    let declared = pet_tools::HostTools::parse(Some(declaration.as_str()));
    let servers = pet_tools::mcp::McpServers::from_host_tools(&declared);
    let server = servers
        .iter()
        .find(|server| server.server_id() == "cross")
        .expect("declared server");
    let pet_tools::mcp::Transport::Http(spec) = &server.doc().transport else {
        panic!("fixture declares an HTTP server");
    };
    let mut session = pet_tools::mcp::oauth::OAuthSession::open(spec)
        .expect("session opens")
        .expect("oauth is configured");
    assert!(
        !session.expired(),
        "a fresh token was written already expired"
    );
    assert_eq!(
        session.access_token().expect("token loads").as_deref(),
        Some(ACCESS_TOKEN)
    );

    let _ = std::fs::remove_file(&token_file);
    fixture.finish();
}

#[test]
fn the_in_process_paste_still_finishes_and_leaves_no_pending_state() {
    let fixture = Fixture::start();
    let token_file = token_path("inline");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    // The older shape: a piped stdin that receives the callback in the same process. It has to
    // keep working — and it must clean up the pending file it now writes on the way in.
    let mut child = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "authorize", "--server", "cross"])
        .env(pet_tools::HOST_TOOLS_ENV, &declaration)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut lines = BufReader::new(child.stdout.take().unwrap());
    let mut first = String::new();
    lines.read_line(&mut first).unwrap();
    let mut second = String::new();
    lines.read_line(&mut second).unwrap();
    let state = query_param(second.trim(), "state");
    writeln!(
        child.stdin.take().unwrap(),
        "http://localhost:8765/callback?code={AUTH_CODE}&state={state}"
    )
    .unwrap();
    let mut rest = String::new();
    lines.read_to_string(&mut rest).unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(rest.contains("Authorization saved"), "{rest}");
    assert!(token_file.exists(), "the in-process paste wrote no token");
    assert!(
        !pending.exists(),
        "the in-process paste left its pending state behind"
    );

    let _ = std::fs::remove_file(&token_file);
    fixture.finish();
}

#[test]
fn callback_refuses_a_state_it_did_not_issue_and_keeps_the_pending_state() {
    let fixture = Fixture::start();
    let token_file = token_path("state");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    let (auth_out, auth_err, ok) = run_authorize(&declaration);
    assert!(
        ok,
        "authorize failed:\nstdout: {auth_out}\nstderr: {auth_err}"
    );
    let state = query_param(&authorization_url(&auth_out), "state");

    let wrong = format!("http://localhost:8765/callback?code={AUTH_CODE}&state=not-the-state");
    let (stdout, stderr, code) = run_callback(&declaration, &wrong);
    assert_eq!(
        code,
        Some(2),
        "wrong state was not refused:\nstdout: {stdout}\nstderr: {stderr}"
    );
    assert!(
        stderr.contains("state mismatch"),
        "the refusal did not name the state:\n{stderr}"
    );
    assert!(
        !token_file.exists(),
        "a mismatched state still wrote a token"
    );
    assert!(
        pending.exists(),
        "a mismatched state threw away the pending exchange"
    );

    // The real callback still works afterwards: a rejected attempt is not a dead end.
    let good = format!("http://localhost:8765/callback?code={AUTH_CODE}&state={state}");
    let (stdout, stderr, code) = run_callback(&declaration, &good);
    assert_eq!(
        code,
        Some(0),
        "retry failed:\nstdout: {stdout}\nstderr: {stderr}"
    );
    assert!(token_file.exists(), "retry wrote no token");
    assert!(!pending.exists(), "retry left the pending state behind");

    let _ = std::fs::remove_file(&token_file);
    fixture.finish();
}

#[test]
fn callback_refuses_an_expired_pending_state_and_drops_it() {
    let fixture = Fixture::start();
    let token_file = token_path("expired");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    let (auth_out, auth_err, ok) = run_authorize(&declaration);
    assert!(
        ok,
        "authorize failed:\nstdout: {auth_out}\nstderr: {auth_err}"
    );
    let state = query_param(&authorization_url(&auth_out), "state");

    let mut stale = read_pending(&pending);
    stale["createdAtMillis"] = json!(1);
    std::fs::write(&pending, serde_json::to_vec(&stale).unwrap()).unwrap();

    let callback = format!("http://localhost:8765/callback?code={AUTH_CODE}&state={state}");
    let (stdout, stderr, code) = run_callback(&declaration, &callback);
    assert_eq!(
        code,
        Some(2),
        "an expired state was accepted:\nstdout: {stdout}\nstderr: {stderr}"
    );
    assert!(
        stderr.contains("expired"),
        "the refusal did not name the expiry:\n{stderr}"
    );
    assert!(!token_file.exists(), "an expired state still wrote a token");
    assert!(
        !pending.exists(),
        "an expired pending state was left on disk"
    );

    fixture.finish();
}

#[test]
fn callback_reports_a_token_file_that_cannot_be_written() {
    let fixture = Fixture::start();
    let token_file = token_path("unwritable");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_dir_all(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    let (auth_out, auth_err, ok) = run_authorize(&declaration);
    assert!(
        ok,
        "authorize failed:\nstdout: {auth_out}\nstderr: {auth_err}"
    );
    let state = query_param(&authorization_url(&auth_out), "state");

    // A directory where the token file should be: the exchange succeeds, the write cannot.
    std::fs::create_dir_all(&token_file).unwrap();
    let callback = format!("http://localhost:8765/callback?code={AUTH_CODE}&state={state}");
    let (stdout, stderr, code) = run_callback(&declaration, &callback);
    assert_eq!(
        code,
        Some(2),
        "an unwritable token file was not an error:\nstdout: {stdout}\nstderr: {stderr}"
    );
    assert!(
        !stdout.contains("Authorization saved"),
        "the CLI claimed success with no token file:\n{stdout}"
    );
    assert!(
        stderr.contains("token file"),
        "the failure did not name the token file:\n{stderr}"
    );
    assert!(
        pending.exists(),
        "a failed write threw away the pending exchange"
    );
    assert!(token_file.is_dir(), "the unwritable target was replaced");

    let _ = std::fs::remove_file(&pending);
    let _ = std::fs::remove_dir_all(&token_file);
    fixture.finish();
}

#[cfg(windows)]
#[test]
fn pending_state_is_readable_only_by_this_account() {
    let fixture = Fixture::start();
    let token_file = token_path("acl");
    let pending = pending_path(&token_file);
    let declaration = fixture.declaration(&token_file);
    let _ = std::fs::remove_file(&token_file);
    let _ = std::fs::remove_file(&pending);

    let (auth_out, auth_err, ok) = run_authorize(&declaration);
    assert!(
        ok,
        "authorize failed:\nstdout: {auth_out}\nstderr: {auth_err}"
    );
    assert!(pending.exists(), "authorize left no pending state");

    let acl = Command::new("icacls.exe")
        .arg(&pending)
        .output()
        .expect("icacls runs on Windows");
    let acl = String::from_utf8_lossy(&acl.stdout).to_string();
    for wide in ["BUILTIN\\Users", "Everyone", "Authenticated Users", "(I)"] {
        assert!(
            !acl.contains(wide),
            "pending state is readable beyond this account ({wide}):\n{acl}"
        );
    }

    // `clear` means the credential is gone — including the half-issued one.
    let cleared = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "clear", "--server", "cross"])
        .env(pet_tools::HOST_TOOLS_ENV, &declaration)
        .output()
        .unwrap();
    assert!(
        cleared.status.success(),
        "clear failed: {}",
        String::from_utf8_lossy(&cleared.stderr)
    );
    assert!(
        !pending.exists(),
        "clear left the pending authorization behind"
    );
    let cleared_stdout = String::from_utf8_lossy(&cleared.stdout);
    assert!(cleared_stdout.contains("environment credentials were not changed"));

    let _ = std::fs::remove_file(&pending);
    fixture.finish();
}
