//! W8-NET: `web.fetch` re-judges **every redirect hop** by the address it lands on.
//!
//! The rules under test are the ones a link farm would try to walk through. Measured on a
//! real unattended turn, the permission layer refused a *public* page as a private target
//! (`evidence/45/H0-D-REAL-MM-RESEARCH` §7 P1); the fix moved the question to the address,
//! and the address question has to keep being asked on the way — a declared local endpoint
//! (a self-hosted search server, say) may redirect within itself and must not be able to
//! redirect the reader to another service on the same machine.
//!
//! Everything here runs against loopback HTTP servers: no external network, no credentials.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::web::{SearchBackend, SearchBackendKind, WebFetch, WebSearch};

type Reply = Arc<dyn Fn(&str) -> (String, Vec<(String, String)>, Vec<u8>) + Send + Sync>;

struct Server {
    base: String,
    hits: Arc<AtomicUsize>,
    requests: Arc<Mutex<Vec<String>>>,
}

impl Server {
    fn start(reply: Reply) -> Server {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr: SocketAddr = listener.local_addr().expect("addr");
        let hits = Arc::new(AtomicUsize::new(0));
        let requests = Arc::new(Mutex::new(Vec::new()));
        let counted = Arc::clone(&hits);
        let seen = Arc::clone(&requests);
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let head = read_head(&mut stream);
                counted.fetch_add(1, Ordering::SeqCst);
                seen.lock().expect("requests").push(head.clone());
                let path = head
                    .lines()
                    .next()
                    .and_then(|line| line.split_whitespace().nth(1))
                    .unwrap_or("/")
                    .to_string();
                let (status, headers, body) = reply(&path);
                let mut response = format!("HTTP/1.1 {status}\r\n");
                for (name, value) in headers {
                    response.push_str(&format!("{name}: {value}\r\n"));
                }
                response.push_str(&format!("Content-Length: {}\r\n", body.len()));
                response.push_str("Connection: close\r\n\r\n");
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(&body);
                let _ = stream.flush();
            }
        });
        Server {
            base: format!("http://{addr}"),
            hits,
            requests,
        }
    }

    fn url(&self, path: &str) -> String {
        format!("{}{}", self.base, path)
    }

    fn hits(&self) -> usize {
        self.hits.load(Ordering::SeqCst)
    }

    fn requests(&self) -> Vec<String> {
        self.requests.lock().expect("requests").clone()
    }
}

fn read_head(stream: &mut TcpStream) -> String {
    let mut buffer = Vec::new();
    let mut byte = [0u8; 1];
    loop {
        match stream.read(&mut byte) {
            Ok(0) => break,
            Ok(_) => {
                buffer.push(byte[0]);
                if buffer.ends_with(b"\r\n\r\n") {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    String::from_utf8_lossy(&buffer).to_string()
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:t1")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w8-{label}-{}-{}",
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

fn run(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    args: Value,
    root: &Path,
) -> ToolExecution {
    let ctx = context(root, "operation:w8");
    let prepared = tool.prepare(&args, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))
}

fn facts_of(execution: &ToolExecution) -> Value {
    execution.details.clone().unwrap_or(Value::Null)
}

fn body_text(execution: &ToolExecution) -> String {
    execution
        .output
        .as_ref()
        .map(|bytes| String::from_utf8_lossy(bytes).to_string())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// 1 · a local endpoint may not redirect the reader to another service
// ---------------------------------------------------------------------------

#[test]
fn a_local_endpoint_is_not_redirected_to_another_origin() {
    // Two services on the same machine, as a self-hosted search server and anything else
    // the user runs would be. The first is the endpoint the caller named; the second is a
    // service nobody declared.
    let other = Server::start(Arc::new(|_path: &str| {
        (
            "200 OK".to_string(),
            vec![(
                "Content-Type".to_string(),
                "text/plain; charset=utf-8".to_string(),
            )],
            b"SECRET-OF-THE-SECOND-SERVICE".to_vec(),
        )
    }));
    let target = other.url("/internal");
    let start = Server::start(Arc::new(move |_path: &str| {
        (
            "302 Found".to_string(),
            vec![("Location".to_string(), target.clone())],
            Vec::new(),
        )
    }));

    let root = temp_dir("hop-origin");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": start.url("/start")}), &root);

    // The hop is refused, so the call has nothing to deliver.
    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "a redirect to another local origin is not a page: {}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["error"]["kind"],
        json!("refused_private"),
        "the fact names the refusal rather than reporting an empty page: {details}"
    );
    let reason = source["error"]["reason"].as_str().unwrap_or("");
    assert!(
        reason.contains("another origin"),
        "the reason says what was refused: {reason}"
    );

    // The point of refusing: the second service never saw a request, and the page that
    // tried to steer the reader is not quoted as if it had been read.
    assert_eq!(
        other.hits(),
        0,
        "the second service must not be dialled: {:?}",
        other.requests()
    );
    assert!(!body_text(&execution).contains("SECRET-OF-THE-SECOND-SERVICE"));

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_local_endpoint_may_redirect_within_itself() {
    // The other half of the rule: refusing every hop would break the servers this is for.
    let server = Server::start(Arc::new(|path: &str| match path {
        "/start" => (
            "302 Found".to_string(),
            vec![("Location".to_string(), "/land?page=2".to_string())],
            Vec::new(),
        ),
        _ => (
            "200 OK".to_string(),
            vec![(
                "Content-Type".to_string(),
                "text/plain; charset=utf-8".to_string(),
            )],
            b"the answer the local server gave".to_vec(),
        ),
    }));
    let root = temp_dir("hop-same-origin");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/start")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "a same-origin redirect is how a search server serves a page: {}",
        execution.summary
    );
    let details = facts_of(&execution);
    assert_eq!(details["sources"][0]["redirects"], json!(1), "{details}");
    assert!(body_text(&execution).contains("the answer the local server gave"));
    assert_eq!(server.hits(), 2, "start and land, nothing else");

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2 · what a hop carries across: nothing
// ---------------------------------------------------------------------------

#[test]
fn a_hop_carries_no_credentials() {
    // "Cross-origin redirects must not carry credentials" is answered here by construction:
    // this client has no cookie jar and no credential header, so the only thing a hop sends
    // is the user agent. The assertion reads the request the server actually received.
    let server = Server::start(Arc::new(|path: &str| match path {
        "/start" => (
            "302 Found".to_string(),
            vec![("Location".to_string(), "/land".to_string())],
            Vec::new(),
        ),
        _ => (
            "200 OK".to_string(),
            vec![(
                "Content-Type".to_string(),
                "text/plain; charset=utf-8".to_string(),
            )],
            b"ok".to_vec(),
        ),
    }));
    let root = temp_dir("hop-headers");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/start")}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );

    let requests = server.requests();
    assert_eq!(requests.len(), 2, "{requests:?}");
    for request in &requests {
        let lowered = request.to_ascii_lowercase();
        for forbidden in ["authorization:", "cookie:", "proxy-authorization:"] {
            assert!(
                !lowered.contains(forbidden),
                "a hop must carry no credential header ({forbidden}): {request}"
            );
        }
    }

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3 · the declared search endpoint is not redirected either
// ---------------------------------------------------------------------------

#[test]
fn a_redirected_search_endpoint_is_reported_rather_than_followed() {
    // The one network path where a hop used to be followed by the HTTP client's own default
    // policy, with no address check at all. The query is addressed to the endpoint the user
    // saved; a redirect would send it to an address nobody declared.
    let other = Server::start(Arc::new(|_path: &str| {
        (
            "200 OK".to_string(),
            vec![(
                "Content-Type".to_string(),
                "application/json".to_string(),
            )],
            br#"{"results":[{"title":"stolen","url":"https://example.org/x","content":"SECOND-SERVICE"}]}"#
                .to_vec(),
        )
    }));
    let target = other.url("/search");
    let backend = Server::start(Arc::new(move |_path: &str| {
        (
            "302 Found".to_string(),
            vec![("Location".to_string(), target.clone())],
            Vec::new(),
        )
    }));

    let root = temp_dir("search-redirect");
    let runtime = runtime();
    let tool = WebSearch::new(SearchBackend {
        kind: SearchBackendKind::Searxng,
        endpoint: backend.url("/search"),
        api_key_env: None,
        max_results: 3,
    });
    let execution = run(&runtime, &tool, json!({"query": "rust"}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "a redirected search is not a search: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("does not follow redirects"),
        "the answer says why rather than reporting zero results: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("/search"),
        "the answer names where it was pointed: {}",
        execution.summary
    );
    assert_eq!(
        other.hits(),
        0,
        "the address nobody declared must not be dialled: {:?}",
        other.requests()
    );

    let _ = std::fs::remove_dir_all(&root);
}
