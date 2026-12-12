use pet_kernel::CancelToken;
use pet_tools::mcp::{McpServerDoc, McpServers};
use serde_json::json;
use std::io::{Read, Write};
use std::net::TcpListener;

#[test]
fn http_error_body_never_reaches_state_reason() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let worker = std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut bytes = [0; 8192];
        let _ = stream.read(&mut bytes).unwrap();
        let body = r#"{"error":"invalid_grant","error_description":"access_token=LEAK_SENTINEL","refresh_token":"LEAK_SENTINEL"}"#;
        write!(
            stream,
            "HTTP/1.1 400 Bad Request\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        )
        .unwrap();
    });
    let doc = McpServerDoc::parse(&json!({"serverId":"leak", "enabled":true,
        "transport":{"kind":"http", "url":format!("http://{address}/mcp")}}))
    .unwrap();
    let servers = McpServers::from_documents(vec![doc], vec![]);
    servers.discover_tools(&CancelToken::new());
    worker.join().unwrap();
    let state = servers.states_json().to_string();
    assert!(
        !state.contains("LEAK_SENTINEL"),
        "response body reached state"
    );
    assert!(state.contains("400"));
}

fn oauth_doc(url: &str, path: &std::path::Path) -> McpServerDoc {
    McpServerDoc::parse(&json!({"serverId":"oauth", "enabled":true,
        "transport":{"kind":"http", "url":url, "oauth":{
            "clientId":"registered-client", "redirectUri":"http://localhost:8765/callback",
            "tokenFile":path}}}))
    .unwrap()
}

#[test]
fn discovery_resolves_challenge_and_ordered_metadata() {
    assert!(oauth_doc("https://example.com/mcp", std::path::Path::new("tokens")).enabled);
    discovery_case();
}
#[test]
fn pkce_is_s256_and_callback_state_is_verified() {
    pkce_case();
}
#[test]
fn refresh_rotates_and_retries_once() {
    refresh_case(false);
}
#[test]
fn refresh_failure_is_visible_and_bounded() {
    refresh_case(true);
}
#[test]
fn clearing_forces_discovery_again() {
    clear_case();
}
#[test]
fn tokens_never_enter_diagnostics() {
    diagnostics_case();
}

struct Fixture {
    base: String,
    calls: std::sync::Arc<std::sync::Mutex<Vec<String>>>,
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    worker: Option<std::thread::JoinHandle<()>>,
}

impl Fixture {
    fn new(fail: bool, fallback: bool) -> Self {
        use std::io::{BufRead, BufReader};
        use std::sync::{
            atomic::{AtomicBool, Ordering},
            Arc, Mutex,
        };
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let origin = base.clone();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let captured = calls.clone();
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = stop.clone();
        let worker = std::thread::spawn(move || {
            let mut posts = 0;
            while !stopped.load(Ordering::SeqCst) {
                let (mut stream, _) = match listener.accept() {
                    Ok(value) => value,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::yield_now();
                        continue;
                    }
                    Err(error) => panic!("{error}"),
                };
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(std::time::Duration::from_secs(3)))
                    .unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                reader.read_line(&mut first).unwrap();
                let mut request = first.clone();
                let mut length = 0;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line == "\r\n" || line.is_empty() {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse().unwrap();
                    }
                    request.push_str(&line);
                }
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                request.push_str(&String::from_utf8_lossy(&body));
                captured.lock().unwrap().push(request);
                let path = first.split_whitespace().nth(1).unwrap_or("");
                let mut status = 200;
                let mut headers = String::new();
                let body = if path == "/mcp" && first.starts_with("GET") {
                    status = 401;
                    if !fallback {
                        headers = format!("WWW-Authenticate: Bearer resource_metadata=\"{origin}/metadata\", scope=\"read\"\r\n");
                    }
                    json!({})
                } else if path == "/metadata" || path == "/.well-known/oauth-protected-resource" {
                    json!({"resource":format!("{origin}/mcp"), "authorization_servers":[format!("{origin}/tenant")], "scopes_supported":["fallback"]})
                } else if path == "/.well-known/openid-configuration/tenant" {
                    json!({"issuer":format!("{origin}/tenant"), "authorization_endpoint":format!("{origin}/authorize"), "token_endpoint":format!("{origin}/token"), "code_challenge_methods_supported":["S256"]})
                } else if path == "/token" {
                    if fail {
                        status = 400;
                        json!({"error":"invalid_grant", "error_description":"SECRET_TOKEN"})
                    } else {
                        json!({"access_token":"NEW_TOKEN", "refresh_token":"ROTATED_TOKEN", "token_type":"Bearer", "expires_in":3600})
                    }
                } else if path == "/mcp" {
                    posts += 1;
                    headers = format!(
                        "WWW-Authenticate: Bearer resource_metadata=\"{origin}/metadata\"\r\n"
                    );
                    if fallback
                        || (posts == 1
                            && !captured
                                .lock()
                                .unwrap()
                                .last()
                                .unwrap()
                                .contains("NEW_TOKEN"))
                    {
                        status = 401;
                        json!({"access_token":"SECRET_TOKEN"})
                    } else {
                        json!({"jsonrpc":"2.0", "id":1, "result":{}})
                    }
                } else {
                    status = 404;
                    json!({})
                };
                let body = body.to_string();
                write!(stream, "HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\n{headers}Content-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
            }
        });
        Self {
            base,
            calls,
            stop,
            worker: Some(worker),
        }
    }
    fn spec(&self, path: &std::path::Path) -> pet_tools::mcp::config::HttpSpec {
        let pet_tools::mcp::Transport::Http(spec) =
            oauth_doc(&format!("{}/mcp", self.base), path).transport
        else {
            unreachable!()
        };
        spec
    }
    fn calls(&self) -> Vec<String> {
        self.calls.lock().unwrap().clone()
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
        self.worker.take().unwrap().join().unwrap();
    }
}
fn token_path(label: &str) -> std::path::PathBuf {
    let root = std::env::var_os("USERPROFILE")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let dir = root.join(format!(
        "pet-oauth-test-{}-{label}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir.join("tokens.json")
}
fn discovery_case() {
    for fallback in [false, true] {
        let fixture = Fixture::new(false, fallback);
        let discovery = pet_tools::mcp::oauth::discover(&format!("{}/mcp", fixture.base)).unwrap();
        assert_eq!(discovery.token_endpoint, format!("{}/token", fixture.base));
        assert_eq!(
            discovery.authorization_endpoint,
            format!("{}/authorize", fixture.base)
        );
        assert_eq!(
            discovery.scope.as_deref(),
            Some(if fallback { "fallback" } else { "read" })
        );
        let calls = fixture.calls();
        let oauth = calls
            .iter()
            .position(|request| {
                request.starts_with("GET /.well-known/oauth-authorization-server/tenant ")
            })
            .unwrap();
        let oidc = calls
            .iter()
            .position(|request| {
                request.starts_with("GET /.well-known/openid-configuration/tenant ")
            })
            .unwrap();
        assert!(oauth < oidc);
        if fallback {
            assert!(calls[1].starts_with("GET /.well-known/oauth-protected-resource/mcp "));
            assert!(calls[2].starts_with("GET /.well-known/oauth-protected-resource "));
        } else {
            assert!(calls[1].starts_with("GET /metadata "));
        }
    }
}
fn pkce_case() {
    use base64::Engine;
    use sha2::{Digest, Sha256};
    let fixture = Fixture::new(false, false);
    let path = token_path("pkce");
    let spec = fixture.spec(&path);
    let wrong = pet_tools::mcp::oauth::Authorization::begin(&spec).unwrap();
    assert!(wrong
        .complete("http://localhost:8765/callback?code=code&state=wrong")
        .unwrap_err()
        .reason
        .contains("state"));
    assert!(!fixture
        .calls()
        .iter()
        .any(|request| request.starts_with("POST /token ")));
    let authorization = pet_tools::mcp::oauth::Authorization::begin(&spec).unwrap();
    let url = reqwest::Url::parse(&authorization.url).unwrap();
    let pairs: std::collections::HashMap<_, _> = url.query_pairs().into_owned().collect();
    assert_eq!(pairs["code_challenge_method"], "S256");
    assert_eq!(pairs["code_challenge"].len(), 43);
    assert_eq!(pairs["state"].len(), 43);
    assert_eq!(pairs["resource"], format!("{}/mcp", fixture.base));
    authorization
        .complete(&format!(
            "http://localhost:8765/callback?code=CODE_SENTINEL&state={}",
            pairs["state"]
        ))
        .unwrap();
    let request = fixture
        .calls()
        .into_iter()
        .find(|request| request.starts_with("POST /token "))
        .unwrap();
    let encoded = request.lines().last().unwrap();
    let form = reqwest::Url::parse(&format!("http://localhost/?{encoded}")).unwrap();
    let fields: std::collections::HashMap<_, _> = form.query_pairs().into_owned().collect();
    let verifier = &fields["code_verifier"];
    assert!((43..=128).contains(&verifier.len()));
    assert_eq!(
        base64::engine::general_purpose::URL_SAFE_NO_PAD
            .encode(Sha256::digest(verifier.as_bytes())),
        pairs["code_challenge"]
    );
    assert!(path.exists());
}
fn seed(path: &std::path::Path, expired: bool) {
    std::fs::write(path, json!({"access_token":"OLD_TOKEN", "refresh_token":"SECRET_TOKEN", "expires_at":if expired { 1 } else { u64::MAX }}).to_string()).unwrap();
}
fn refresh_case(fail: bool) {
    use pet_tools::mcp::{http::HttpWire, McpWire};
    for expired in [false, true] {
        let fixture = Fixture::new(fail, false);
        let path = token_path(if fail { "fail" } else { "refresh" });
        seed(&path, expired);
        let spec = fixture.spec(&path);
        let doc = oauth_doc(&spec.url, &path);
        let mut wire = HttpWire::open(&doc, &spec).unwrap();
        let outcome = wire.exchange(
            &json!({"jsonrpc":"2.0", "id":1,"method":"ping"}),
            std::time::Instant::now() + std::time::Duration::from_secs(10),
            &CancelToken::new(),
        );
        let calls = fixture.calls();
        if fail {
            assert!(outcome.unwrap_err().reason.contains("HTTP 400"));
            assert_eq!(
                calls
                    .iter()
                    .filter(|request| request.starts_with("POST /token "))
                    .count(),
                1
            );
        } else {
            assert!(outcome.is_ok());
            assert!(calls.iter().any(|request| request
                .to_ascii_lowercase()
                .contains("authorization: bearer new_token")));
            let stored: serde_json::Value =
                serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
            assert_eq!(stored["refresh_token"], "ROTATED_TOKEN");
            assert_eq!(
                calls
                    .iter()
                    .filter(|request| request.starts_with("POST /mcp "))
                    .count(),
                if expired { 1 } else { 2 }
            );
            assert_eq!(
                calls
                    .iter()
                    .filter(|request| request.starts_with("POST /token "))
                    .count(),
                1
            );
        }
        assert!(calls.len() <= 8);
    }
}
fn clear_case() {
    {
        use pet_tools::mcp::{http::HttpWire, McpWire};
        let fixture = Fixture::new(false, true);
        let path = token_path("still-unauthorized");
        seed(&path, false);
        let spec = fixture.spec(&path);
        let mut wire = HttpWire::open(&oauth_doc(&spec.url, &path), &spec).unwrap();
        let fault = wire
            .exchange(
                &json!({"id":1}),
                std::time::Instant::now() + std::time::Duration::from_secs(10),
                &CancelToken::new(),
            )
            .unwrap_err();
        assert!(fault.reason.contains("401"));
        let calls = fixture.calls();
        assert_eq!(
            calls
                .iter()
                .filter(|request| request.starts_with("POST /token "))
                .count(),
            1
        );
        assert_eq!(
            calls
                .iter()
                .filter(|request| request.starts_with("POST /mcp "))
                .count(),
            2
        );
    }
    let fixture = Fixture::new(false, false);
    let path = token_path("clear");
    seed(&path, false);
    let spec = fixture.spec(&path);
    let mut session = pet_tools::mcp::oauth::OAuthSession::open(&spec)
        .unwrap()
        .unwrap();
    assert!(session.access_token().unwrap().is_some());
    assert_eq!(
        pet_tools::mcp::oauth::clear(spec.oauth.as_ref().unwrap()).unwrap(),
        path
    );
    assert!(!path.exists());
    assert!(session.access_token().unwrap().is_none());
    assert!(session
        .authorization_required()
        .reason
        .contains("authorization required"));
    assert!(fixture
        .calls()
        .iter()
        .any(|request| request.starts_with("GET /metadata ")));
}
fn diagnostics_case() {
    let fixture = Fixture::new(true, false);
    let path = token_path("diagnostics");
    seed(&path, false);
    let doc = oauth_doc(&format!("{}/mcp", fixture.base), &path);
    let description = doc.describe_json().to_string();
    let servers = McpServers::from_documents(vec![doc], vec![]);
    servers.discover_tools(&CancelToken::new());
    let state = servers.states_json().to_string();
    for secret in ["OLD_TOKEN", "SECRET_TOKEN", "NEW_TOKEN", "ROTATED_TOKEN"] {
        assert!(!state.contains(secret));
        assert!(!description.contains(secret));
    }
    assert!(state.contains("HTTP 400"));
}
