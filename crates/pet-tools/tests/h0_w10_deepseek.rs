//! W10: the DeepSeek tool APIs as **one more optional backend**, never a replacement.
//!
//! The mandate for this lane is a constraint, not a preference: the Harness must not be bound
//! to any single provider. So every capability DeepSeek offers here is added as *one more entry
//! in an existing list* (or as its own default-off setting), the existing entries keep their
//! bytes, and a deployment that declares nothing behaves exactly as it did before this file
//! existed.
//!
//! What the measured surface of the service forces into the implementation
//! (`evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md` §2.1, §2.2):
//!
//! * **There is no "no results" shape.** A random-string query comes back `200` with ten
//!   results whose `rerank_score` sits in 0.05–0.11, so "nothing matched" has to be decided by
//!   a score floor — and it must be reported as *no relevant match*, a different fact from a
//!   body that could not be parsed at all. Collapsing the two would turn a parser defect into
//!   "the web has nothing about this".
//! * **`title` may be the empty string.** A UI that keys on it shows a blank row, so the parser
//!   falls back to `site_name` and then to the URL — the value is still the service's, nothing
//!   is invented.
//! * **The fetch fallback cannot tell its three 404s apart** (dead host, upstream 404,
//!   unsupported content type) and **refuses PDFs outright**. The first means one honest
//!   sentence instead of a guessed cause; the second means a PDF must never be "fetched" as
//!   page text — it goes to the document worker / OCR.
//! * **A slow upstream 404 took 10.7 s**, so a two-second deadline would report a timeout where
//!   the service actually answered.
//!
//! Red-then-green: this file was written before the `deepseek` variant, the score floor and the
//! fetch fallback existed; the first run failed to compile against the missing surface
//! (`E0432 unresolved import`), then failed behaviourally against stubs. Both real outputs are
//! recorded in `evidence/45/H0-FIX-W10-BACKEND-2026-11-16.md`.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::host::HostTools;
use pet_tools::web::{
    parse_results, FetchFallback, SearchBackend, SearchBackendKind, SearchHit, WebFetch, WebSearch,
    DEEPSEEK_MIN_RERANK, EXTRACTION_HOST_FETCH,
};

// ---------------------------------------------------------------------------
// A real HTTP server on loopback that remembers what it was sent.
// ---------------------------------------------------------------------------

type Reply = Arc<dyn Fn(&str) -> (String, Vec<(String, String)>, Vec<u8>) + Send + Sync>;

#[derive(Clone, Debug, Default)]
struct Request {
    head: String,
    body: String,
}

impl Request {
    fn header(&self, name: &str) -> Option<String> {
        let wanted = name.to_ascii_lowercase();
        self.head.lines().skip(1).find_map(|line| {
            let (key, value) = line.split_once(':')?;
            if key.trim().to_ascii_lowercase() == wanted {
                Some(value.trim().to_string())
            } else {
                None
            }
        })
    }

    fn line(&self) -> String {
        self.head.lines().next().unwrap_or("").to_string()
    }

    fn json(&self) -> Value {
        serde_json::from_str(&self.body).unwrap_or(Value::Null)
    }
}

struct Server {
    base: String,
    requests: Arc<Mutex<Vec<Request>>>,
}

impl Server {
    fn start(reply: Reply) -> Server {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().expect("addr");
        let requests = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::clone(&requests);
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let Some(request) = read_request(&mut stream) else {
                    continue;
                };
                let path = request
                    .head
                    .lines()
                    .next()
                    .and_then(|line| line.split_whitespace().nth(1))
                    .unwrap_or("/")
                    .to_string();
                seen.lock().expect("requests").push(request);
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
            requests,
        }
    }

    fn url(&self, path: &str) -> String {
        format!("{}{path}", self.base)
    }

    fn count(&self) -> usize {
        self.requests.lock().expect("requests").len()
    }

    fn last(&self) -> Request {
        self.requests
            .lock()
            .expect("requests")
            .last()
            .cloned()
            .unwrap_or_default()
    }
}

/// Reads one request completely: head plus `Content-Length` bytes of body. A `POST` whose body
/// is left in the socket would let a test "see" only the headers and pass without the shape
/// ever being checked.
fn read_request(stream: &mut TcpStream) -> Option<Request> {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        if let Some(end) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&buffer[..end + 4]).to_string();
            let length = head
                .lines()
                .find_map(|line| {
                    let (key, value) = line.split_once(':')?;
                    key.trim()
                        .eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().ok())
                        .flatten()
                })
                .unwrap_or(0);
            while buffer.len() < end + 4 + length {
                match stream.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(read) => buffer.extend_from_slice(&chunk[..read]),
                    Err(_) => break,
                }
            }
            let body_end = (end + 4 + length).min(buffer.len());
            return Some(Request {
                head,
                body: String::from_utf8_lossy(&buffer[end + 4..body_end]).to_string(),
            });
        }
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
            Err(_) => break,
        }
        if buffer.len() > 256 * 1024 {
            break;
        }
    }
    None
}

fn reply_json(payload: &'static str) -> Reply {
    Arc::new(move |_path: &str| {
        (
            "200 OK".to_string(),
            vec![("Content-Type".to_string(), "application/json".to_string())],
            payload.as_bytes().to_vec(),
        )
    })
}

fn reply_status(status: &'static str, payload: &'static str) -> Reply {
    Arc::new(move |_path: &str| {
        (
            status.to_string(),
            vec![("Content-Type".to_string(), "application/json".to_string())],
            payload.as_bytes().to_vec(),
        )
    })
}

fn failing_upstream() -> Reply {
    Arc::new(|_path: &str| {
        (
            "404 Not Found".to_string(),
            vec![("Content-Type".to_string(), "text/html".to_string())],
            b"<html>nope</html>".to_vec(),
        )
    })
}

// ---------------------------------------------------------------------------
// Harness plumbing
// ---------------------------------------------------------------------------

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
        .with_turn("turn:w10")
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
        "pet-tools-w10-{label}-{}-{}",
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
    let ctx = context(root, "operation:w10");
    let prepared = tool.prepare(&args, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))
}

fn body_text(execution: &ToolExecution) -> String {
    execution
        .output
        .as_ref()
        .map(|bytes| String::from_utf8_lossy(bytes).to_string())
        .unwrap_or_default()
}

fn facts_of(execution: &ToolExecution) -> Value {
    execution.details.clone().unwrap_or(Value::Null)
}

fn deepseek_backend(server: &Server, key_env: &str) -> SearchBackend {
    SearchBackend {
        kind: SearchBackendKind::Deepseek,
        endpoint: server.url("/v1/tools/search"),
        api_key_env: Some(key_env.to_string()),
        max_results: 6,
    }
}

// ---------------------------------------------------------------------------
// ① search: one more backend in the list, not a replacement
// ---------------------------------------------------------------------------

#[test]
fn deepseek_is_appended_to_the_backend_list_and_changes_nothing_else() {
    assert_eq!(
        SearchBackendKind::parse("deepseek"),
        Some(SearchBackendKind::Deepseek),
        "a declaration that names `deepseek` has to be speakable"
    );
    assert_eq!(
        SearchBackendKind::parse(" DeepSeek "),
        Some(SearchBackendKind::Deepseek),
        "the declaration is matched the way the other three are"
    );
    assert_eq!(SearchBackendKind::Deepseek.as_str(), "deepseek");
    assert!(SearchBackendKind::Deepseek.needs_key());

    // The existing three keep their spelling and their order: `supported()` is the list a
    // refusal quotes, and reordering it would rewrite every existing refusal message.
    assert_eq!(
        SearchBackendKind::supported(),
        &["tavily", "bocha", "searxng", "deepseek"],
        "deepseek is appended; the three existing backends are untouched"
    );

    // An unknown engine is still refused — adding one engine must not make the list permissive.
    assert_eq!(SearchBackendKind::parse("baidu"), None);
}

#[test]
fn a_deepseek_declaration_produces_a_search_tool_and_an_undeclared_one_does_not() {
    std::env::set_var("W10_SEARCH_KEY", "w10-secret-value");
    let declaration = json!({
        "webSearch": {
            "backend": "deepseek",
            "endpoint": "https://api.deepseek.com/v1/tools/search",
            "apiKeyEnv": "W10_SEARCH_KEY",
            "maxResults": 6
        }
    });
    let host = HostTools::parse(Some(&declaration.to_string()));
    let backend = match host
        .web_search
        .as_ref()
        .expect("a declared deepseek backend is usable")
    {
        // W11-WEBBRIDGE split the declaration into two wires; this one has to be the API wire,
        // otherwise the assertions below would be reading a host-served backend's fields.
        pet_tools::SearchSource::Api(backend) => backend,
        other => panic!("a JSON backend must stay on the API wire: {other:?}"),
    };
    assert_eq!(backend.kind, SearchBackendKind::Deepseek);
    assert_eq!(backend.max_results, 6);
    assert_eq!(host.web_search_problem, None);
    assert!(
        !declaration.to_string().contains("w10-secret-value"),
        "the declaration names the variable, never the value"
    );

    // No declaration at all is still "no search tool" — the default deployment is unchanged.
    let silent = HostTools::parse(None);
    assert!(silent.web_search.is_none());
    assert!(silent.web_search_problem.is_none());
}

#[test]
fn the_documented_shape_is_read_and_an_empty_title_falls_back_to_the_site_name() {
    let payload = json!({
        "results": [
            {
                "title": "",
                "site_name": "DeepSeek",
                "url": "https://api-docs.deepseek.com/zh-cn/quick_start/your_first_api_call.md",
                "summary": "首次调用 API",
                "snippet": "DeepSeek API 使用与 OpenAI 兼容的格式",
                "rerank_score": 2.210979461669922
            },
            {
                "title": "Rust async book",
                "site_name": "rust-lang.github.io",
                "url": "https://rust-lang.github.io/async-book/",
                "summary": "Cancelling a future drops it.",
                "snippet": "",
                "rerank_score": 1.7
            }
        ]
    });
    let hits: Vec<SearchHit> =
        parse_results(SearchBackendKind::Deepseek, &payload).expect("the documented shape parses");
    assert_eq!(hits.len(), 2);
    assert_eq!(
        hits[0].title, "DeepSeek",
        "an empty title falls back to the site name; a blank row is not an answer"
    );
    assert_eq!(hits[0].snippet, "首次调用 API", "the snippet is `summary`");
    assert_eq!(
        hits[0].score,
        Some(2.210979461669922),
        "the rerank score is kept: it is how 'nothing matched' is decided"
    );
    assert_eq!(hits[1].title, "Rust async book");

    // An answer that has no `results` array is a *shape* failure, not "zero results".
    let broken = json!({"error": {"message": "boom"}});
    let why = parse_results(SearchBackendKind::Deepseek, &broken)
        .expect_err("a body without `results` cannot be read as zero results");
    assert!(
        why.contains("results"),
        "the refusal names what is missing: {why}"
    );
}

#[test]
fn ten_low_scoring_results_are_reported_as_no_relevant_match_not_as_a_parse_error() {
    std::env::set_var("W10_LOW_SCORE_KEY", "w10-low-score");
    // The measured behaviour: a random-string query comes back 200 with ten results whose
    // rerank_score is 0.05–0.11. Treating `len(results)==0` as the empty test would report
    // ten junk links as ten answers.
    let payload = json!({
        "results": (0..10)
            .map(|index| json!({
                "title": format!("irrelevant {index}"),
                "site_name": "junk.example",
                "url": format!("https://junk.example/{index}"),
                "summary": "nothing to do with the question",
                "rerank_score": 0.05 + (index as f64) * 0.006
            }))
            .collect::<Vec<Value>>()
    })
    .to_string();
    let leaked: &'static str = Box::leak(payload.into_boxed_str());
    let server = Server::start(reply_json(leaked));
    let tool = WebSearch::new(SearchBackend {
        kind: SearchBackendKind::Deepseek,
        endpoint: server.url("/v1/tools/search"),
        api_key_env: Some("W10_LOW_SCORE_KEY".to_string()),
        // The documented default: ten results per call, all of them junk for a random string.
        max_results: 10,
    });
    let root = temp_dir("search-low-score");
    let execution = run(&runtime(), &tool, json!({"query": "qzxwvjbrm"}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "a low-relevance answer is a successful call that found nothing relevant: {}",
        execution.summary
    );
    let facts = facts_of(&execution);
    assert_eq!(
        facts["results"].as_array().map(Vec::len),
        Some(0),
        "below the floor is not a result to hand the model: {facts}"
    );
    assert_eq!(
        facts["emptyReason"],
        json!("low_relevance"),
        "the reason is named, so 'nothing matched' and 'the parser broke' stay different facts: \
         {facts}"
    );
    assert_eq!(facts["dropped"], json!(10), "all ten were dropped: {facts}");
    assert_eq!(
        facts["droppedBestScore"],
        json!(0.05 + 9.0 * 0.006),
        "the best score it saw is reported, so the threshold is checkable: {facts}"
    );
    assert_eq!(facts["scoreFloor"], json!(DEEPSEEK_MIN_RERANK), "{facts}");
    assert!(
        execution.summary.contains("0.5"),
        "the answer states the floor it applied: {}",
        execution.summary
    );
    assert!(
        execution.summary.to_lowercase().contains("no relevant")
            || execution.summary.contains("没有相关"),
        "the sentence is 'no relevant match', not 'zero results': {}",
        execution.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_body_that_is_not_the_contract_is_a_failure_and_never_an_empty_result() {
    std::env::set_var("W10_SHAPE_KEY", "w10-shape");
    let server = Server::start(reply_json(r#"{"nope": 1}"#));
    let tool = WebSearch::new(deepseek_backend(&server, "W10_SHAPE_KEY"));
    let root = temp_dir("search-shape");
    let execution = run(&runtime(), &tool, json!({"query": "anything"}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "a body without `results` cannot be reported as 'no results': {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("results"),
        "the failure says which part of the contract is missing: {}",
        execution.summary
    );
    assert!(execution.output.is_none(), "nothing may be invented");

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_request_is_the_documented_shape_and_the_key_travels_only_in_the_header() {
    std::env::set_var("W10_KEY_ENV", "w10-key-value-should-not-leak");
    let server = Server::start(reply_json(r#"{"results": []}"#));
    let tool = WebSearch::new(deepseek_backend(&server, "W10_KEY_ENV"));
    let root = temp_dir("search-request");
    let execution = run(&runtime(), &tool, json!({"query": "rust async"}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );

    let request = server.last();
    assert!(
        request.line().starts_with("POST "),
        "the endpoint takes a POST: {}",
        request.line()
    );
    assert_eq!(
        request.header("authorization").as_deref(),
        Some("Bearer w10-key-value-should-not-leak"),
        "the key is a bearer header and nothing else"
    );
    let body = request.json();
    assert_eq!(body["query"], json!("rust async"));
    assert_eq!(
        body["count"],
        json!(6),
        "`count` is the declared maxResults; the documented default is 10 and the range is 1..=50"
    );
    assert_eq!(
        body["need_content"],
        json!(false),
        "content is bought per token, so the search does not ask for it: reading a page is \
         web.fetch's job"
    );
    assert!(
        !request.body.contains("w10-key-value-should-not-leak"),
        "the key must not appear in the body: {}",
        request.body
    );

    // Nor in what the model is handed.
    let facts = facts_of(&execution);
    assert!(!body_text(&execution).contains("w10-key-value-should-not-leak"));
    assert!(
        !facts.to_string().contains("w10-key-value-should-not-leak"),
        "{facts}"
    );
    assert_eq!(
        facts["request"]["keyEnv"],
        json!("W10_KEY_ENV"),
        "the record names the variable, not the value: {facts}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn turning_deepseek_off_leaves_every_other_backend_working() {
    // The lane's hard requirement: no existing backend may degrade because a new one was
    // added. Each of the three is driven over real HTTP through its own wire format.
    let root = temp_dir("search-others");
    let runtime = runtime();
    std::env::set_var("W10_TAVILY_KEY", "w10-tavily");

    let tavily = Server::start(reply_json(
        r#"{"results":[{"title":"A","url":"https://a.example/x","content":"a snippet"},
                       {"title":"B","url":"https://b.example/y","content":"b snippet"}]}"#,
    ));
    let bocha = Server::start(reply_json(
        r#"{"data":{"webPages":{"value":[{"name":"C","url":"https://c.example/z","summary":"c"}]}}}"#,
    ));
    let searxng = Server::start(reply_json(
        r#"{"results":[{"title":"D","url":"https://d.example/w","content":"d"},
                       {"title":"E","url":"https://e.example/v","content":"e"},
                       {"title":"F","url":"https://f.example/u","content":"f"}]}"#,
    ));

    let cases: Vec<(SearchBackend, usize)> = vec![
        (
            SearchBackend {
                kind: SearchBackendKind::Tavily,
                endpoint: tavily.url("/search"),
                api_key_env: Some("W10_TAVILY_KEY".to_string()),
                max_results: 5,
            },
            2,
        ),
        (
            SearchBackend {
                kind: SearchBackendKind::Bocha,
                endpoint: bocha.url("/v1/web-search"),
                api_key_env: Some("W10_TAVILY_KEY".to_string()),
                max_results: 5,
            },
            1,
        ),
        (
            SearchBackend {
                kind: SearchBackendKind::Searxng,
                endpoint: searxng.url("/search"),
                api_key_env: None,
                max_results: 5,
            },
            3,
        ),
    ];
    for (backend, expected) in cases {
        let kind = backend.kind;
        let tool = WebSearch::new(backend);
        let execution = run(&runtime, &tool, json!({"query": "unchanged"}), &root);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{kind} must keep working with deepseek merely *available*: {}",
            execution.summary
        );
        let facts = facts_of(&execution);
        assert_eq!(
            facts["results"].as_array().map(Vec::len),
            Some(expected),
            "{kind} still reports every result it got: {facts}"
        );
        assert_eq!(facts["backend"]["kind"], json!(kind.as_str()), "{facts}");
        // The score floor belongs to the backend that reports scores. Applying it to a backend
        // that does not would silently delete every result it ever returns.
        assert_eq!(
            facts["emptyReason"],
            Value::Null,
            "{kind} has no emptyReason — nothing was filtered: {facts}"
        );
    }

    // The same results parse with no score at all: the field is additive.
    let hits = parse_results(
        SearchBackendKind::Tavily,
        &json!({"results":[{"title":"A","url":"https://a.example/x","content":"s"}]}),
    )
    .expect("a tavily answer still parses");
    assert_eq!(hits[0].score, None, "a backend without scores reports none");

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ② fetch: an optional fallback, default off, PDF-refusing, one honest 404
// ---------------------------------------------------------------------------

fn fallback_for(server: &Server, key_env: &str) -> FetchFallback {
    FetchFallback {
        endpoint: server.url("/v1/tools/fetch"),
        api_key_env: Some(key_env.to_string()),
        timeout_ms: 30_000,
    }
}

#[test]
fn without_a_declaration_the_fetch_path_is_byte_for_byte_todays() {
    let root = temp_dir("fetch-default");
    let primary = Server::start(failing_upstream());
    let fallback = Server::start(reply_json(r#"{"title":"t","content":"never asked"}"#));
    std::env::set_var("W10_FETCH_KEY", "w10-fetch");

    let tool = WebFetch::default();
    let url = primary.url("/gone");
    let execution = run(&runtime(), &tool, json!({"url": url}), &root);
    let facts = facts_of(&execution);
    assert_eq!(
        facts["sources"][0]["error"]["kind"],
        json!("not_found"),
        "the local read still fails as it did: {facts}"
    );
    assert_eq!(
        fallback.count(),
        0,
        "with no declaration nothing is sent anywhere — the default deployment is unchanged"
    );

    // And the fallback object alone does nothing until a reader is built with it.
    let declared = fallback_for(&fallback, "W10_FETCH_KEY");
    assert_eq!(declared.endpoint, fallback.url("/v1/tools/fetch"));

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_declared_fallback_reads_a_page_this_machine_could_not_and_says_who_read_it() {
    let root = temp_dir("fetch-fallback");
    let primary = Server::start(failing_upstream());
    let fallback = Server::start(reply_json(
        r##"{"title":"Async book","content":"# Cancellation\n\nCancelling a future drops it."}"##,
    ));
    std::env::set_var("W10_FALLBACK_KEY", "w10-fallback-key");

    let tool = WebFetch::with_fallback(
        Duration::from_millis(30_000),
        fallback_for(&fallback, "W10_FALLBACK_KEY"),
    );
    let url = primary.url("/async-book");
    let execution = run(&runtime(), &tool, json!({"url": url.clone()}), &root);
    let facts = facts_of(&execution);
    assert_eq!(
        facts["sources"][0]["error"],
        Value::Null,
        "the fallback answered, so the source is readable: {facts}"
    );
    assert_eq!(
        facts["sources"][0]["extraction"],
        json!(EXTRACTION_HOST_FETCH),
        "the answer says the bytes came from the fetch service, not from this machine: {facts}"
    );
    assert_eq!(
        facts["sources"][0]["via"],
        json!("deepseek.fetch"),
        "and which service it was: {facts}"
    );
    let text = body_text(&execution);
    assert!(text.contains("Cancelling a future drops it."), "{text}");
    assert!(
        text.contains("deepseek.fetch"),
        "the section a reader sees also names the service — a page read by a third party is a \
         different fact from a page read here: {text}"
    );

    let request = fallback.last();
    assert!(request.line().starts_with("POST "), "{}", request.line());
    assert_eq!(
        request.header("authorization").as_deref(),
        Some("Bearer w10-fallback-key"),
        "the second service is called with the declared credential, in the header only"
    );
    assert_eq!(
        request.json()["url"],
        json!(url),
        "the URL the caller named is what was sent: {}",
        request.body
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_pdf_is_never_sent_to_the_fetch_service_and_says_why() {
    let root = temp_dir("fetch-pdf");
    let primary = Server::start(failing_upstream());
    let fallback = Server::start(reply_json(r#"{"title":"","content":"pretend text"}"#));
    std::env::set_var("W10_PDF_KEY", "w10-pdf-key");

    let tool = WebFetch::with_fallback(
        Duration::from_millis(30_000),
        fallback_for(&fallback, "W10_PDF_KEY"),
    );
    let url = primary.url("/papers/attention.pdf");
    let execution = run(&runtime(), &tool, json!({"url": url}), &root);
    let facts = facts_of(&execution);
    let error = &facts["sources"][0]["error"];
    assert_eq!(
        error["kind"],
        json!("pdf_needs_ocr"),
        "a PDF that could not be read is a PDF problem, not a missing page: {facts}"
    );
    let reason = error["reason"].as_str().unwrap_or("");
    assert!(
        reason.to_lowercase().contains("pdf"),
        "the sentence names the format: {reason}"
    );
    assert!(
        reason.contains("OCR") || reason.contains("document"),
        "and says what does read it (OCR / the document worker): {reason}"
    );
    assert_eq!(
        fallback.count(),
        0,
        "the service answers 404 for PDFs, so a PDF must not be sent at all — a 404 there would \
         be indistinguishable from a dead host"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_fetch_service_404_is_one_honest_sentence_and_is_not_retried() {
    let root = temp_dir("fetch-404");
    let primary = Server::start(failing_upstream());
    let fallback = Server::start(reply_status(
        "404 Not Found",
        r#"{"error":{"message":"failed to fetch URL (request_id: req-42)"}}"#,
    ));
    std::env::set_var("W10_404_KEY", "w10-404-key");

    let tool = WebFetch::with_fallback(
        Duration::from_millis(30_000),
        fallback_for(&fallback, "W10_404_KEY"),
    );
    let url = primary.url("/somewhere");
    let execution = run(&runtime(), &tool, json!({"url": url}), &root);
    let facts = facts_of(&execution);
    let error = &facts["sources"][0]["error"];
    assert_eq!(error["kind"], json!("not_found"), "{facts}");
    let reason = error["reason"].as_str().unwrap_or("");
    assert!(
        reason.contains("req-42"),
        "the service's own request id is kept, so a person can ask about it: {reason}"
    );
    assert!(
        reason.to_lowercase().contains("cannot")
            || reason.contains("不可区分")
            || reason.contains("does not distinguish"),
        "the answer says the service cannot tell its 404s apart instead of guessing a cause: \
         {reason}"
    );
    assert_eq!(
        fallback.count(),
        1,
        "a 404 is not retried: this is a definitive answer, not a transient failure"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_fetch_fallback_that_times_out_states_its_deadline_and_still_reports_the_first_failure() {
    let root = temp_dir("fetch-timeout");
    let primary = Server::start(failing_upstream());
    // A server that accepts the connection and never answers within the deadline.
    let slow = Server::start(Arc::new(|_path: &str| {
        std::thread::sleep(Duration::from_millis(1_500));
        (
            "200 OK".to_string(),
            vec![("Content-Type".to_string(), "application/json".to_string())],
            br#"{"title":"late","content":"too late"}"#.to_vec(),
        )
    }));
    std::env::set_var("W10_SLOW_KEY", "w10-slow-key");

    let tool = WebFetch::with_fallback(
        Duration::from_millis(30_000),
        FetchFallback {
            endpoint: slow.url("/v1/tools/fetch"),
            api_key_env: Some("W10_SLOW_KEY".to_string()),
            timeout_ms: 300,
        },
    );
    let url = primary.url("/slow");
    let execution = run(&runtime(), &tool, json!({"url": url}), &root);
    let facts = facts_of(&execution);
    let error = &facts["sources"][0]["error"];
    assert_eq!(error["kind"], json!("timeout"), "{facts}");
    let reason = error["reason"].as_str().unwrap_or("");
    assert!(
        reason.contains("300") || reason.contains("300 ms"),
        "the deadline it hit is stated: {reason}"
    );
    assert!(
        reason.contains("404")
            || reason.contains("not_found")
            || reason.to_lowercase().contains("local"),
        "the reason the fallback was tried at all is kept, so the first failure is not lost: \
         {reason}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_fetch_fallback_is_parsed_from_the_same_declaration_channel() {
    std::env::set_var("W10_DECL_KEY", "w10-decl-key");
    let declaration = json!({
        "fetchFallback": {
            "backend": "deepseek",
            "endpoint": "https://api.deepseek.com/v1/tools/fetch",
            "apiKeyEnv": "W10_DECL_KEY"
        }
    });
    let host = HostTools::parse(Some(&declaration.to_string()));
    let fallback = host
        .fetch_fallback
        .as_ref()
        .expect("a declared fetch fallback is kept");
    assert_eq!(fallback.endpoint, "https://api.deepseek.com/v1/tools/fetch");
    assert_eq!(fallback.api_key_env.as_deref(), Some("W10_DECL_KEY"));
    assert!(
        fallback.timeout_ms >= 15_000,
        "the deadline covers the measured 10.7 s upstream 404: {}",
        fallback.timeout_ms
    );

    // Not declared → nothing, and no complaint: silence is the default deployment.
    let silent = HostTools::parse(None);
    assert!(silent.fetch_fallback.is_none());
    assert!(silent.fetch_fallback_problem.is_none());

    // Declared but unusable → no fallback and a recorded reason (never a half-configured one).
    let broken = json!({"fetchFallback": {"backend": "unknown", "endpoint": "https://x.example/"}});
    let host = HostTools::parse(Some(&broken.to_string()));
    assert!(host.fetch_fallback.is_none());
    assert!(
        host.fetch_fallback_problem
            .as_deref()
            .unwrap_or_default()
            .len()
            > 10,
        "the refusal is a sentence: {:?}",
        host.fetch_fallback_problem
    );
}
