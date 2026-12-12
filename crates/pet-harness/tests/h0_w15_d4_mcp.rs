use serde_json::json;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::process::{Command, Stdio};

#[test]
fn mcp_cli_authorizes_via_stdin_and_clears_named_file() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    let origin = base.clone();
    let worker = std::thread::spawn(move || {
        for _ in 0..4 {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(std::time::Duration::from_secs(10)))
                .unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut first = String::new();
            reader.read_line(&mut first).unwrap();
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
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap();
            let path = first.split_whitespace().nth(1).unwrap();
            let (status, headers, body) = match path {
                "/mcp" => (
                    401,
                    format!("WWW-Authenticate: Bearer resource_metadata=\"{origin}/metadata\"\r\n"),
                    json!({}),
                ),
                "/metadata" => (
                    200,
                    String::new(),
                    json!({"resource":format!("{origin}/mcp"),"authorization_servers":[origin]}),
                ),
                "/.well-known/oauth-authorization-server" => (
                    200,
                    String::new(),
                    json!({"issuer":origin,"authorization_endpoint":format!("{origin}/authorize"),"token_endpoint":format!("{origin}/token"),"code_challenge_methods_supported":["S256"]}),
                ),
                "/token" => (
                    200,
                    String::new(),
                    json!({"access_token":"CLI_SECRET", "refresh_token":"CLI_REFRESH", "token_type":"Bearer", "expires_in":3600}),
                ),
                _ => panic!("unexpected request"),
            };
            let body = body.to_string();
            write!(stream, "HTTP/1.1 {status} Fixture\r\n{headers}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
        }
    });
    let root = std::env::var_os("USERPROFILE")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let path = root.join(format!(
        "pet-mcp-cli-{}-{}.json",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let config = json!({"mcp":{"servers":[{"serverId":"cli","enabled":true,"transport":{"kind":"http","url":format!("{base}/mcp"),"oauth":{"clientId":"registered","redirectUri":"http://localhost:8765/callback","tokenFile":path}}}]}}).to_string();
    let mut child = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "authorize", "--server", "cli"])
        .env(pet_tools::HOST_TOOLS_ENV, &config)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut output = BufReader::new(child.stdout.take().unwrap());
    let mut line = String::new();
    output.read_line(&mut line).unwrap();
    let mut url = String::new();
    output.read_line(&mut url).unwrap();
    let state = url
        .trim()
        .split('?')
        .nth(1)
        .unwrap()
        .split('&')
        .find_map(|pair| pair.strip_prefix("state="))
        .unwrap()
        .to_string();
    writeln!(
        child.stdin.take().unwrap(),
        "http://localhost:8765/callback?code=CLI_CODE&state={state}"
    )
    .unwrap();
    let mut rest = String::new();
    output.read_to_string(&mut rest).unwrap();
    let result = child.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(rest.contains("Authorization saved"));
    for secret in ["CLI_SECRET", "CLI_REFRESH", "CLI_CODE"] {
        assert!(!rest.contains(secret));
    }
    assert!(path.exists());
    worker.join().unwrap();
    let clear = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "clear", "--server", "cli"])
        .env(pet_tools::HOST_TOOLS_ENV, &config)
        .output()
        .unwrap();
    assert!(clear.status.success());
    assert!(!path.exists());
    let cleared = String::from_utf8_lossy(&clear.stdout);
    assert!(cleared.contains(path.to_string_lossy().as_ref()));
    assert!(cleared.contains("environment credentials were not changed"));
}

#[test]
fn mcp_cli_rejects_missing_server_without_disclosing_input() {
    let result = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .args(["mcp", "callback"])
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&result.stderr).contains("requires --server"));
}
