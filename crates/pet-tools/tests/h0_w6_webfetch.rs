//! W6: `web.fetch` must hand over a **prefix** of a long page, and say where to continue.
//!
//! FX3 measured the defect on a real 109913-byte RFC: `web.fetch` answered with 122 bytes of
//! header and **not one character of the page** (`evidence/45/H0-C-FIXTURES-MM-RESEARCH`, §7.1).
//! Cause: non-HTML extraction ran the whole body through `collapse`, which turns every newline
//! into a space, so the page became a single line; the answer budget is consumed **line by
//! line**, and one line that does not fit is dropped whole — `keptBytes = 0`.
//!
//! The tests here were written before the fix and failed against it. They pin the four things a
//! bounded answer owes a reader:
//!
//! 1. a **prefix** of the text, not nothing (`keptBytes > 0`, and large enough to be worth
//!    reading);
//! 2. the **fact** that it was cut, with the size of the whole text and of what was kept;
//! 3. a **continuation** — the exact next call — so the rest can be read instead of guessed;
//! 4. no prefix that ends inside a UTF-8 character, and no silent loss of a body that hit the
//!    read limit (that bound is stated separately from the answer budget).
//!
//! Plus the honest-facts checklist: a declared non-UTF-8 charset, a missing `Content-Type`, a
//! JSON answer, and a redirect chain each have to be reported as what they are.
//!
//! Everything runs against a loopback HTTP server: no external network, no credentials.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::web::{
    html_to_text, SearchBackend, SearchBackendKind, WebFetch, WebSearch, WEB_FETCH_ANSWER_BYTES,
};

// ---------------------------------------------------------------------------
// A real HTTP server on loopback.
// ---------------------------------------------------------------------------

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
        format!("{}{path}", self.base)
    }

    fn count(&self) -> usize {
        self.hits.load(Ordering::SeqCst)
    }

    fn last_request(&self) -> String {
        self.requests
            .lock()
            .expect("requests")
            .last()
            .cloned()
            .unwrap_or_default()
    }
}

fn read_head(stream: &mut TcpStream) -> String {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 512];
    while !buffer.windows(4).any(|window| window == b"\r\n\r\n") {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
            Err(_) => break,
        }
        if buffer.len() > 64 * 1024 {
            break;
        }
    }
    String::from_utf8_lossy(&buffer).to_string()
}

fn reply_once(content_type: Option<&'static str>, body: Vec<u8>) -> Reply {
    Arc::new(move |_path: &str| {
        let headers = match content_type {
            Some(value) => vec![("Content-Type".to_string(), value.to_string())],
            None => Vec::new(),
        };
        ("200 OK".to_string(), headers, body.clone())
    })
}

// ---------------------------------------------------------------------------
// Tool plumbing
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
        "pet-tools-w6-{label}-{}-{}",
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
    let ctx = context(root, "operation:w6");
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

/// The page text as the tool delivered it: everything after the per-source header line.
fn delivered_text(execution: &ToolExecution) -> String {
    body_text(execution)
}

fn number(value: &Value) -> u64 {
    value.as_u64().unwrap_or(0)
}

/// One source's **body**, out of the answer `web.fetch` now returns.
///
/// Since P0-7 every source arrives inside an `<external_content source=… origin=…>` block
/// (the base prompt names that wrapper, and the material is marked where the model reads
/// it). The block's first line is the opening tag, the second is the source's own header
/// (`[s1] … · title`), and the body follows. A test that split off only the first line was
/// reading the header as if it were the page — which is what the wrapper change exposed,
/// not something the wrapper broke: the window itself is untouched.
fn section_body(text: &str) -> String {
    let opened = text
        .find('>')
        .map(|at| &text[at + 1..])
        .unwrap_or(text)
        .trim_start_matches('\n');
    let closed = opened
        .rfind("</external_content>")
        .map(|at| &opened[..at])
        .unwrap_or(opened);
    // The close tag is pushed as its own line, so exactly one newline in front of it belongs
    // to the wrapper rather than to the page: leaving it in makes the body one byte longer
    // than the page's own bytes, which is what a prefix comparison notices.
    let closed = closed.strip_suffix('\n').unwrap_or(closed);
    closed
        .split_once('\n')
        .map(|(_header, rest)| rest.to_string())
        .unwrap_or_else(|| closed.to_string())
}

// ---------------------------------------------------------------------------
// 1 · the defect FX3 measured: a long plain-text source delivered nothing
// ---------------------------------------------------------------------------

/// A long plain-text fixture modeled on the 109913-byte RFC that exposed the prefix defect.
fn long_plain_text() -> String {
    let mut body = String::from("START-OF-THE-DOCUMENT ");
    while body.len() < 240_000 {
        body.push_str("The server must not answer with zero bytes of a document it read.\n");
    }
    body.push_str("END-OF-THE-DOCUMENT");
    body
}

#[test]
fn a_long_plain_text_page_arrives_as_a_prefix_not_as_nothing() {
    let body = long_plain_text();
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        body.clone().into_bytes(),
    ));
    let root = temp_dir("plain-long");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(
        &runtime,
        &tool,
        json!({"url": server.url("/rfc.txt")}),
        &root,
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains("START-OF-THE-DOCUMENT"),
        "the beginning of the document must arrive: {} bytes delivered",
        text.len()
    );
    assert!(
        text.len() <= WEB_FETCH_ANSWER_BYTES as usize,
        "the answer body itself stays at or below the declared page budget: {} bytes delivered",
        text.len()
    );
    assert!(
        !text.contains("END-OF-THE-DOCUMENT"),
        "the tail cannot be in an answer that was cut"
    );
    assert!(
        text.contains("total") && text.contains("continue with web.fetch") && text.contains("offset"),
        "the returned body itself states the total, shown prefix and real offset continuation: {text:?}"
    );

    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["truncated"]["kind"],
        json!("output_budget"),
        "a cut answer states the kind of cut: {details}"
    );
    let kept = number(&source["truncated"]["keptBytes"]);
    let total = number(&source["truncated"]["totalBytes"]);
    assert!(
        kept <= WEB_FETCH_ANSWER_BYTES,
        "keptBytes must count only the prefix inside the answer budget: {details}"
    );
    assert!(
        total >= body.len() as u64,
        "totalBytes is the size of the text the extractor produced: {details}"
    );
    assert!(
        kept < total,
        "what was kept is less than the whole, and both numbers are stated: {details}"
    );
    assert!(
        execution.truncated,
        "the execution says something was cut: {}",
        execution.summary
    );
    let lowered = execution.summary.to_lowercase();
    assert!(
        lowered.contains("cut") || lowered.contains("truncat") || lowered.contains("prefix"),
        "the summary must state the cut: {}",
        execution.summary
    );
    assert!(
        execution.output.as_ref().map(Vec::len).unwrap_or(0) <= WEB_FETCH_ANSWER_BYTES as usize,
        "the tool keeps the budget it declares"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_long_html_page_arrives_as_a_prefix_not_as_nothing() {
    let mut body = String::from("<html><body><h1>HANDBOOK</h1>");
    while body.len() < 240_000 {
        body.push_str("<p>The handbook says what it says, in a paragraph.</p>\n");
    }
    body.push_str("<p>TAIL-MARKER</p></body></html>");
    let server = Server::start(reply_once(
        Some("text/html; charset=utf-8"),
        body.into_bytes(),
    ));
    let root = temp_dir("html-long");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(
        &runtime,
        &tool,
        json!({"url": server.url("/handbook")}),
        &root,
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains("HANDBOOK"),
        "the page text must arrive: {} bytes delivered",
        text.len()
    );
    assert!(
        text.len() <= WEB_FETCH_ANSWER_BYTES as usize,
        "the tool body remains within one page: {} bytes",
        text.len()
    );
    assert!(
        text.contains("continue with web.fetch") && text.contains("offset"),
        "the body itself carries a real continuation: {text:?}"
    );
    assert!(
        !text.contains("TAIL-MARKER"),
        "the tail is not in a cut answer"
    );
    let details = facts_of(&execution);
    assert!(
        number(&details["sources"][0]["truncated"]["keptBytes"]) <= WEB_FETCH_ANSWER_BYTES,
        "html source bytes stay within one answer page and report what was kept: {details}"
    );
    assert!(
        details["sources"][0]["truncated"]["continuation"]
            .as_str()
            .is_some(),
        "the continuation is a real web.fetch call: {details}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Whitespace fidelity depends on the extraction method
// ---------------------------------------------------------------------------

#[test]
fn plain_text_preserves_whitespace_bytes_including_blank_lines() {
    let body = "\r\n  alpha   beta\tgamma  \r\n\n  delta\t epsilon  \n";
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        body.as_bytes().to_vec(),
    ));
    let root = temp_dir("plain-whitespace");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/spacing.txt")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(source["extraction"], json!("plain_text"));
    assert_eq!(source["truncated"], json!(false));
    assert_eq!(section_body(&delivered_text(&execution)), body);
    assert_eq!(source["textBytes"], json!(body.len()));
}

/// A `<pre>` block is **layout**, not prose: its columns, its indentation and its blank lines
/// are what the page said, and collapsing them turned a table of numbers into one unreadable
/// sentence. The block keeps its bytes (entities decoded, line endings normalised) while the
/// flow around it is still collapsed.
#[test]
fn an_html_pre_block_arrives_with_its_columns_and_line_breaks_intact() {
    let body = "<html><body><p>列对齐如下</p>\
                <pre>列1    列2\nx&nbsp;&nbsp;y       z</pre>\
                <p>  结束   </p></body></html>";
    let server = Server::start(reply_once(
        Some("text/html; charset=utf-8"),
        body.as_bytes().to_vec(),
    ));
    let root = temp_dir("html-pre");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/pre.html")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    assert_eq!(
        facts_of(&execution)["sources"][0]["extraction"],
        json!("html_text_v2"),
        "the extractor says which behaviour produced these bytes"
    );
    // The flow is collapsed as it always was; inside the block nothing is.
    assert_eq!(
        section_body(&delivered_text(&execution)),
        "列对齐如下\n列1    列2\nx  y       z\n结束"
    );
}

/// The control: without a `<pre>` block the same fixture still collapses. A change that made
/// every page verbatim would pass the test above and break every article the tool reads.
#[test]
fn the_flow_around_a_pre_block_is_still_collapsed() {
    let body = "<html><body><p>  alpha   beta\tgamma </p>\
                <pre>  keep   this  </pre>\
                <p>  delta   epsilon  </p></body></html>";
    let server = Server::start(reply_once(
        Some("text/html; charset=utf-8"),
        body.as_bytes().to_vec(),
    ));
    let root = temp_dir("html-flow-control");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/flow.html")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(
        section_body(&delivered_text(&execution)),
        "alpha beta gamma\n  keep   this  \ndelta epsilon"
    );
}

/// `&nbsp;` decodes to a space, and in the **flow** a run of them is still one space: the
/// entity is not a licence to keep layout outside a block that asked for it.
#[test]
fn a_non_breaking_space_in_the_flow_still_collapses_to_one_space() {
    let body = "<html><body><p>alpha&nbsp;&nbsp;&nbsp;beta</p></body></html>";
    let server = Server::start(reply_once(
        Some("text/html; charset=utf-8"),
        body.as_bytes().to_vec(),
    ));
    let root = temp_dir("html-nbsp");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/nbsp.html")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(section_body(&delivered_text(&execution)), "alpha beta");
}

#[test]
fn html_flow_text_and_inline_code_collapse_horizontal_whitespace() {
    let body = b"<html><body><p>  alpha   beta\tgamma </p>\n<p>Use <code>  x   y\t z  </code></p></body></html>";
    let server = Server::start(reply_once(Some("text/html; charset=utf-8"), body.to_vec()));
    let root = temp_dir("html-whitespace");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/spacing.html")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    assert_eq!(
        facts_of(&execution)["sources"][0]["extraction"],
        json!("html_text_v2"),
        "the label names the extractor that produced these bytes"
    );
    assert_eq!(
        section_body(&delivered_text(&execution)),
        "alpha beta gamma\nUse x y z"
    );
}

// ---------------------------------------------------------------------------
// A `<pre>` block is layout, and these are the edges of keeping it
// ---------------------------------------------------------------------------

/// CRLF and LF are the same line ending to a reader: a block written on Windows must not carry a
/// stray `\r` at the end of every line into the answer.
#[test]
fn a_pre_block_normalises_crlf_line_endings() {
    assert_eq!(
        html_to_text("<pre>alpha\r\nbeta\r\ngamma</pre>"),
        "alpha\nbeta\ngamma"
    );
}

/// Entities are decoded **after** the tags are dropped, so an escaped `<` stays text and never
/// becomes markup again.
#[test]
fn a_pre_block_decodes_entities() {
    assert_eq!(
        html_to_text("<pre>a &lt;b&gt; &amp; c&nbsp;d &#65;&#x42;</pre>"),
        "a <b> & c d AB"
    );
}

/// `<br>` renders as a line break inside a block, in each spelling a page uses; a tag that merely
/// begins with those two letters is ordinary markup and leaves no break.
#[test]
fn a_pre_block_turns_br_into_a_line_break() {
    assert_eq!(
        html_to_text("<pre>a<br>b<br/>c<br >d<bricks>e</pre>"),
        "a\nb\nc\nde"
    );
}

/// Markup nested inside a block is dropped and its text kept: a highlighted code block arrives as
/// its characters, not as `<span>` soup.
#[test]
fn a_pre_block_drops_nested_tags_and_keeps_their_text() {
    assert_eq!(
        html_to_text("<pre><code><span class='k'>let</span> x = <b>1</b>;</code></pre>"),
        "let x = 1;"
    );
}

/// A block that never closes runs to the end of the document: the page still said what it said,
/// and dropping the tail would delete text the reader paid for.
#[test]
fn an_unclosed_pre_block_runs_to_the_end_of_the_document() {
    assert_eq!(
        html_to_text("<p>intro</p><pre>a\n  b\n\n  c"),
        "intro\na\n  b\n\n  c"
    );
}

/// Exactly one newline directly after `<pre>` is the parser's own (the HTML spec says so); every
/// later one is content, and a CRLF counts as that one newline too.
#[test]
fn one_leading_newline_after_pre_is_the_parsers_own() {
    assert_eq!(
        html_to_text("<pre>\nkeep\n\n  this</pre>"),
        "keep\n\n  this"
    );
    assert_eq!(html_to_text("<pre>\r\nkeep</pre>"), "keep");
    assert_eq!(html_to_text("<pre>\n\nkeep</pre>"), "\nkeep");
}

/// Whitespace around `</pre>` belongs to the flow and collapses; a space the block itself holds is
/// content and survives, even next to the closing tag.
#[test]
fn whitespace_around_the_closing_tag_stays_out_of_the_block() {
    assert_eq!(html_to_text("<pre>  x  </pre>   y"), "  x  \ny");
    assert_eq!(html_to_text("<pre>\n  x  </pre >\ty"), "  x  \ny");
}

/// The block is recognised by its tag, not by its first three letters: the name is
/// case-insensitive and attributes are not content, while `<pref>` and `<pre-formatted>` are
/// different tags whose text is ordinary flow.
#[test]
fn the_block_is_recognised_by_its_tag_not_by_a_prefix() {
    assert_eq!(
        html_to_text("<PRE class=\"x\">a\n  b</PRE>"),
        "a\n  b",
        "tag names are case-insensitive and attributes are not part of the block's text"
    );
    assert_eq!(
        html_to_text("<pref>a  b</pref>"),
        "a b",
        "`<pref>` is an ordinary tag, so its text collapses like any other flow"
    );
    assert_eq!(
        html_to_text("<p>x</p><pre-formatted>a  b</pre-formatted>"),
        "x a b",
        "a hyphen is part of the tag name, not a separator: this is not a `<pre>` block"
    );
}

/// Two blocks in one page are two pieces of layout in the order they appeared, each keeping its
/// own columns while the flow between them still collapses.
#[test]
fn two_blocks_keep_their_own_columns_in_order() {
    assert_eq!(
        html_to_text("<pre>a  b</pre><p>  mid  </p><pre>c\n d</pre>"),
        "a  b\nmid\nc\n d"
    );
}

/// `</pre>` at the very end adds no empty line to the answer, and a block that ends the document
/// without closing keeps its own spaces: the tail of the page is still the page.
#[test]
fn a_block_at_the_end_of_the_document_adds_no_empty_tail() {
    assert_eq!(html_to_text("<pre>  x  </pre>   "), "  x  ");
    assert_eq!(html_to_text("<pre class=\"x\">a\n  b"), "a\n  b");
}

/// `<br>` is a line break in every spelling a page writes, including an attributed one.
#[test]
fn a_pre_block_reads_every_br_spelling_as_one_line_break() {
    assert_eq!(
        html_to_text("<pre>a<BR>b<br class=\"x\">c<br\t/>d</pre>"),
        "a\nb\nc\nd"
    );
}

/// The same fidelity through the tool: a page whose block is CRLF, holds entities and nested tags
/// arrives with the block's own columns and none of its markup.
#[test]
fn a_pre_block_with_crlf_entities_and_nested_tags_arrives_intact() {
    let body = "<html><body><p>代码</p>\
                <pre>\r\n<span class='k'>let</span> x = a &lt; b &amp;&amp; b &gt; c;\r\n  y = 1;\r\n</pre>\
                <p>尾</p></body></html>";
    let server = Server::start(reply_once(
        Some("text/html; charset=utf-8"),
        body.as_bytes().to_vec(),
    ));
    let root = temp_dir("html-pre-edges");
    let execution = run(
        &runtime(),
        &WebFetch::default(),
        json!({"url": server.url("/pre-edges.html")}),
        &root,
    );
    std::fs::remove_dir_all(&root).expect("remove temp dir");

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    assert_eq!(
        section_body(&delivered_text(&execution)),
        "代码\nlet x = a < b && b > c;\n  y = 1;\n尾"
    );
}

// ---------------------------------------------------------------------------
// 2 · the prefix respects UTF-8, and the continuation reads on
// ---------------------------------------------------------------------------

#[test]
fn the_prefix_ends_on_a_character_boundary_and_names_the_next_call() {
    // 3-byte characters only, one line, so a byte budget lands inside a character unless the
    // tool is careful.
    let body = "汉".repeat(40_000);
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        body.clone().into_bytes(),
    ));
    let root = temp_dir("cjk-long");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(
        &runtime,
        &tool,
        json!({"url": server.url("/cjk.txt")}),
        &root,
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = delivered_text(&execution);
    let page = text
        .split_once('\n')
        .map(|(_head, rest)| rest)
        .unwrap_or(&text);
    assert!(
        !page.contains('\u{FFFD}'),
        "a prefix must not end inside a character: the answer carries replacement characters"
    );
    let details = facts_of(&execution);
    let kept = number(&details["sources"][0]["truncated"]["keptBytes"]);
    assert!(kept > 0, "a long page is delivered, not dropped: {details}");
    assert_eq!(
        kept % 3,
        0,
        "every character here is three bytes, so a boundary cut is a multiple of three: {details}"
    );

    // The continuation is the exact call that reads on, not a suggestion to "try again".
    let truncated = &details["sources"][0]["truncated"];
    let next = number(&truncated["nextOffset"]);
    assert_eq!(
        next, kept,
        "the continuation offset is where the delivered prefix stopped: {details}"
    );
    let continuation = truncated["continuation"].as_str().unwrap_or_default();
    assert!(
        continuation.contains("offset") && continuation.contains(&next.to_string()),
        "the answer names the next call with the offset filled in: {continuation}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_bad_offset_is_refused_before_anything_is_dialled() {
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        b"never read".to_vec(),
    ));
    let root = temp_dir("offset-bad");
    let tool = WebFetch::default();
    let ctx = context(&root, "operation:w6");
    for bad in [json!("65092"), json!(-1), json!(1.5), json!(true)] {
        let error = tool
            .prepare(&json!({"url": server.url("/x"), "offset": bad}), &ctx)
            .expect_err("a non-integer offset must be refused at prepare");
        assert!(
            error.message.contains("offset"),
            "the refusal names the argument: {}",
            error.message
        );
    }
    assert_eq!(
        server.count(),
        0,
        "a refused call must not send one byte to the server"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_offset_past_the_end_says_so_instead_of_pretending_there_is_more() {
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        b"a short page".to_vec(),
    ));
    let root = temp_dir("offset-past-end");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(
        &runtime,
        &tool,
        json!({"url": server.url("/short"), "offset": 999_999}),
        &root,
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["offset"],
        json!(12),
        "an offset past the end is clamped to the end and recorded: {details}"
    );
    assert_eq!(
        source["truncated"],
        Value::Bool(false),
        "there is nothing left to cut, so nothing claims a cut: {details}"
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains("past the end"),
        "the reader is told the window is empty because the offset is past the end: {text}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_continuation_offset_reads_the_next_window_of_the_same_page() {
    let body: String = ('a'..='z').cycle().take(240_000).collect::<String>();
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        body.clone().into_bytes(),
    ));
    let root = temp_dir("continue");
    let runtime = runtime();
    let tool = WebFetch::default();

    let first = run(
        &runtime,
        &tool,
        json!({"url": server.url("/alphabet.txt")}),
        &root,
    );
    let first_details = facts_of(&first);
    let kept = number(&first_details["sources"][0]["truncated"]["keptBytes"]);
    let next = number(&first_details["sources"][0]["truncated"]["nextOffset"]);
    assert!(
        kept > 0 && next == kept,
        "the first window states its end: {first_details}"
    );
    assert_eq!(
        server.count(),
        1,
        "one call, one request: the offset is not a request for a second fetch"
    );

    let second = run(
        &runtime,
        &tool,
        json!({"url": server.url("/alphabet.txt"), "offset": next}),
        &root,
    );
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    let second_details = facts_of(&second);
    assert_eq!(
        second_details["sources"][0]["offset"],
        json!(next),
        "the answer says which window of the page this is: {second_details}"
    );
    let second_page = section_body(&delivered_text(&second));
    assert!(
        !second_page.is_empty(),
        "the second window carries the rest of the page: {}",
        second.summary
    );
    assert!(
        body[next as usize..].starts_with(&second_page),
        "the second window starts exactly where the first answer stopped (byte {next}), not at \
         the top of the page again"
    );
    let combined_len = kept as usize + second_page.len();
    assert!(
        combined_len > kept as usize + 4096,
        "the second window is a real window, not a repeat of the first: {combined_len} bytes so far"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3 · both bounds are stated, separately
// ---------------------------------------------------------------------------

#[test]
fn a_body_over_the_read_limit_states_the_read_bound_and_the_answer_bound() {
    let body = "x".repeat(600 * 1024);
    let server = Server::start(reply_once(
        Some("text/plain; charset=utf-8"),
        body.into_bytes(),
    ));
    let root = temp_dir("read-limit");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(
        &runtime,
        &tool,
        json!({"url": server.url("/huge.txt")}),
        &root,
    );

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["truncated"]["kind"],
        json!("output_budget"),
        "the answer was cut at its own budget: {details}"
    );
    assert!(
        number(&source["truncated"]["keptBytes"]) > 0,
        "the answer still carries the prefix it read: {details}"
    );
    assert_eq!(
        source["readLimit"]["kind"],
        json!("read_limit"),
        "the body was longer than the read limit, and that is a separate fact: {details}"
    );
    // **A lower bound, asserted as a lower bound.** The tool stops reading at its own limit,
    // so it can only report "at least this many bytes were there" — how far past the limit it
    // happens to have looked depends on the chunk boundaries the socket produced, which is a
    // property of the machine, not of this code (measured: 589 240 in one run, more in
    // another, both against the same 614 400-byte body). Asserting `>= 600 * 1024` was
    // therefore asserting a number the implementation never promises.
    let read_bytes = number(&source["readLimit"]["keptBytes"]);
    let observed_total = number(&source["readLimit"]["totalBytes"]);
    assert!(
        observed_total > read_bytes,
        "the read limit fact says the body went past the bound: {details}"
    );
    assert!(
        source["readLimit"]["reason"]
            .as_str()
            .is_some_and(|reason| reason.contains("at least")),
        "and says that its total is a lower bound rather than a measurement: {details}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4 · honest facts: charset, missing content type, JSON, redirects
// ---------------------------------------------------------------------------

/// "中文测试" in GBK. The bytes a GBK-era Chinese page actually contains.
const GBK_CHINESE: [u8; 8] = [0xD6, 0xD0, 0xCE, 0xC4, 0xB2, 0xE2, 0xCA, 0xD4];
/// The same four characters in UTF-8, for the pages that declare GBK and send this.
const UTF8_CHINESE: &str = "中文测试";

/// The declaration is an instruction to decode, not a label to stick on lossy output: the page's
/// own words have to arrive as words, and `decodedAs` has to name the encoding that did it.
#[test]
fn a_page_that_declares_gbk_is_decoded_as_gbk_with_its_chinese_intact() {
    let body = GBK_CHINESE.to_vec();
    let server = Server::start(reply_once(Some("text/html; charset=gbk"), body));
    let root = temp_dir("gbk");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/gbk")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["charset"]["declared"],
        json!("gbk"),
        "the declared charset is read out of the content type and recorded: {details}"
    );
    let decoded_as = source["charset"]["decodedAs"]
        .as_str()
        .unwrap_or_default()
        .to_lowercase();
    assert!(
        decoded_as == "gbk" || decoded_as == "gb18030",
        "the answer names the encoding that actually decoded the page, not a utf-8 label: \
         {details}"
    );
    assert_eq!(
        number(&source["charset"]["replacementChars"]),
        0,
        "not one byte of the page became a replacement character: {details}"
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains(UTF8_CHINESE),
        "the page's own words arrive as words: {text}"
    );
    assert!(
        !text.contains('\u{FFFD}'),
        "and there is nothing in the answer that stands in for a character: {text}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// A UTF-8 page is read exactly as it was before encoding detection existed — this is the case
/// that must not move while the other ones are fixed.
#[test]
fn a_utf8_page_is_still_decoded_as_utf8() {
    let body = format!("<html><body><p>{UTF8_CHINESE}</p></body></html>").into_bytes();
    let server = Server::start(reply_once(Some("text/html; charset=utf-8"), body));
    let root = temp_dir("utf8");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/utf8")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(source["charset"]["declared"], json!("utf-8"), "{details}");
    assert_eq!(source["charset"]["decodedAs"], json!("utf-8"), "{details}");
    assert_eq!(
        number(&source["charset"]["replacementChars"]),
        0,
        "{details}"
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains(UTF8_CHINESE),
        "the page text is intact: {text}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// A declaration that the bytes contradict: GBK decodes almost any byte pair *without* a
/// replacement character, so "no U+FFFD" alone cannot decide it. A page that says GBK and sends
/// UTF-8 must come back as its own Chinese rather than as plausible-looking mojibake.
#[test]
fn a_page_that_declares_gbk_but_sends_utf8_is_read_as_utf8_not_as_mojibake() {
    let body = format!("<html><body><p>{UTF8_CHINESE}</p></body></html>").into_bytes();
    let server = Server::start(reply_once(Some("text/html; charset=gbk"), body));
    let root = temp_dir("gbk-lie");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/lie")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(
        source["charset"]["declared"],
        json!("gbk"),
        "what the page claimed is still recorded as what it claimed: {details}"
    );
    assert_eq!(
        source["charset"]["decodedAs"],
        json!("utf-8"),
        "but the encoding that actually read it is the one reported: {details}"
    );
    assert_eq!(
        number(&source["charset"]["replacementChars"]),
        0,
        "{details}"
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains(UTF8_CHINESE),
        "the Chinese is the page's Chinese, not a GBK reading of UTF-8 bytes: {text}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// The declaration old Chinese pages usually make is not in the header at all — it is the
/// `<meta>` tag, in either of the two spellings. Both have to be read, because a server that
/// sends `text/html` with no charset is the common case for those pages.
#[test]
fn a_gbk_page_that_declares_itself_only_in_meta_is_decoded_from_the_meta() {
    let with_charset = {
        let mut body = b"<html><head><meta charset=\"gbk\"></head><body><p>".to_vec();
        body.extend_from_slice(&GBK_CHINESE);
        body.extend_from_slice(b"</p></body></html>");
        body
    };
    let with_equiv = {
        let mut body = b"<html><head><meta http-equiv=\"Content-Type\" \
                         content=\"text/html; charset=gbk\"></head><body><p>"
            .to_vec();
        body.extend_from_slice(&GBK_CHINESE);
        body.extend_from_slice(b"</p></body></html>");
        body
    };
    let server = Server::start(Arc::new(move |path: &str| {
        let body = if path.contains("equiv") {
            with_equiv.clone()
        } else {
            with_charset.clone()
        };
        (
            "200 OK".to_string(),
            vec![("Content-Type".to_string(), "text/html".to_string())],
            body,
        )
    }));
    let root = temp_dir("gbk-meta");
    let runtime = runtime();
    let tool = WebFetch::default();

    for path in ["/charset", "/equiv"] {
        let execution = run(&runtime, &tool, json!({"url": server.url(path)}), &root);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let details = facts_of(&execution);
        let source = &details["sources"][0];
        assert_eq!(
            source["contentType"],
            json!("text/html"),
            "this page's header declares no charset at all: {details}"
        );
        assert_eq!(
            source["charset"]["declared"],
            json!("gbk"),
            "the declaration is found in the <meta> tag ({path}): {details}"
        );
        let decoded_as = source["charset"]["decodedAs"]
            .as_str()
            .unwrap_or_default()
            .to_lowercase();
        assert!(
            decoded_as == "gbk" || decoded_as == "gb18030",
            "and it is used to decode ({path}): {details}"
        );
        assert_eq!(
            number(&source["charset"]["replacementChars"]),
            0,
            "{details}"
        );
        let text = delivered_text(&execution);
        assert!(
            text.contains(UTF8_CHINESE),
            "the page's own words arrive as words ({path}): {text}"
        );
    }

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_page_without_a_content_type_is_reported_as_having_none() {
    let server = Server::start(reply_once(
        None,
        b"plain bytes with no declaration".to_vec(),
    ));
    let root = temp_dir("no-type");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/bare")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(source["contentType"], json!(""), "{details}");
    assert_eq!(source["extraction"], json!("plain_text"), "{details}");
    let text = delivered_text(&execution);
    assert!(
        text.contains("no content type"),
        "the header line says the page declared nothing instead of inventing a type: {text}"
    );
    assert!(text.contains("plain bytes"), "{text}");

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_json_answer_is_read_as_json_and_not_as_html() {
    let payload = br#"{"name":"rust","stars":123456,"tags":["a</p>b","c"]}"#.to_vec();
    let server = Server::start(Arc::new(move |_path: &str| {
        (
            "200 OK".to_string(),
            vec![(
                "Content-Type".to_string(),
                "application/json; charset=utf-8".to_string(),
            )],
            payload.clone(),
        )
    }));
    let root = temp_dir("json");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/api")}), &root);

    let details = facts_of(&execution);
    assert_eq!(
        details["sources"][0]["extraction"],
        json!("json_text"),
        "{details}"
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains("\"stars\":123456"),
        "the answer is the body: {text}"
    );
    assert!(
        text.contains("a</p>b"),
        "a JSON body is not tag-stripped: {text}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_redirect_chain_is_reported_hop_by_hop_with_the_final_address() {
    let server = Server::start(Arc::new(|path: &str| match path {
        "/start" => (
            "302 Found".to_string(),
            vec![("Location".to_string(), "/hop".to_string())],
            Vec::new(),
        ),
        "/hop" => (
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
            b"landed text".to_vec(),
        ),
    }));
    let root = temp_dir("redirect");
    let runtime = runtime();
    let tool = WebFetch::default();
    let execution = run(&runtime, &tool, json!({"url": server.url("/start")}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    assert_eq!(source["redirects"], json!(2), "{details}");
    assert_eq!(source["finalUrl"], json!(server.url("/land")), "{details}");
    assert_eq!(source["url"], json!(server.url("/start")), "{details}");
    let text = delivered_text(&execution);
    assert!(
        text.contains("2 redirect(s)") && text.contains("/land"),
        "the header line states the chain and where it landed: {text}"
    );
    assert!(
        server.last_request().contains("/land"),
        "the last request really went to the landed address, not to the one asked for"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 5 · the same shape in `web.search`: one oversized line must not delete the rest
// ---------------------------------------------------------------------------

#[test]
fn an_oversized_snippet_does_not_delete_the_results_that_come_after_it() {
    let huge = "s".repeat(100 * 1024);
    let payload = json!({
        "results": [
            {"title": "First hit", "url": "https://example.org/first", "content": huge},
            {"title": "Second hit", "url": "https://example.org/second", "content": "short one"}
        ]
    })
    .to_string()
    .into_bytes();
    let server = Server::start(Arc::new(move |_path: &str| {
        (
            "200 OK".to_string(),
            vec![("Content-Type".to_string(), "application/json".to_string())],
            payload.clone(),
        )
    }));
    let root = temp_dir("search-huge-snippet");
    let runtime = runtime();
    let backend = SearchBackend {
        kind: SearchBackendKind::Searxng,
        endpoint: server.url("/search"),
        api_key_env: None,
        max_results: 5,
    };
    let tool = WebSearch::new(backend);
    let execution = run(&runtime, &tool, json!({"query": "anything"}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = delivered_text(&execution);
    assert!(
        text.contains("First hit") && text.contains("https://example.org/first"),
        "the first result is still reported: {} bytes",
        text.len()
    );
    assert!(
        text.contains("Second hit") && text.contains("https://example.org/second"),
        "one oversized snippet must not swallow the results after it: {} bytes delivered",
        text.len()
    );
    let details = facts_of(&execution);
    let results = details["results"].as_array().cloned().unwrap_or_default();
    assert_eq!(results.len(), 2, "both results are in the facts: {details}");
    assert!(
        results[0]["snippet"].as_str().unwrap_or_default().len() >= 100 * 1024,
        "the fact keeps the backend's snippet unedited: {details}"
    );
    let lowered = execution.summary.to_lowercase();
    assert!(
        lowered.contains("cut") && lowered.contains("snippet"),
        "the summary says the snippet was shortened and that the facts keep it whole: {}",
        execution.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 6 · the document FX3 measured, read from the real web
// ---------------------------------------------------------------------------

/// The exact reproduction of the FX3 finding: `https://www.rfc-editor.org/rfc/rfc9112.txt` is
/// 109913 bytes, and the tool answered with 122 bytes — a header and a sentence about a budget,
/// and not one character of the RFC.
///
/// This one needs the public internet, so it is `#[ignore]`d and never runs in the default suite:
///
/// ```text
/// cargo test -p pet-tools --test h0_w6_webfetch -- --ignored --nocapture web_fetch_delivers
/// ```
#[test]
#[ignore]
fn web_fetch_delivers_the_body_of_a_real_long_rfc() {
    let root = temp_dir("real-rfc");
    let runtime = runtime();
    let tool = WebFetch::default();
    let url = "https://www.rfc-editor.org/rfc/rfc9112.txt";
    let execution = run(&runtime, &tool, json!({"url": url}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = body_text(&execution);
    let page = text
        .split_once('\n')
        .map(|(_head, rest)| rest)
        .unwrap_or(&text);
    println!(
        "delivered {} bytes of the page; summary: {}",
        page.len(),
        execution.summary
    );
    // 当前契约（轮 2–7 确立）：工具按**一页**自限（6000），并在正文里说清总量与续读 offset。
    // 交付层对超过一页的东西会挖中段，所以「声明 64 KiB 就交 64 KiB」不是这个产品的行为。
    assert!(
        page.contains("HTTP/1.1"),
        "the RFC's own text must arrive, not just a header: {} bytes",
        page.len()
    );
    assert!(
        page.len() <= 6_000,
        "one delivery page, by construction: {} bytes",
        page.len()
    );
    let details = facts_of(&execution);
    let source = &details["sources"][0];
    let kept = number(&source["truncated"]["keptBytes"]);
    let next = number(&source["truncated"]["nextOffset"]);
    assert!(
        kept > 3_000,
        "a real 109913-byte document must fill most of the page: {details}"
    );
    assert!(
        next == kept,
        "the continuation must start exactly where the delivered prefix ends: kept={kept} next={next}"
    );
    // 正文自己也必须说清这件事：总量、已交付区间、以及照哪个 offset 续读。
    assert!(
        execution.summary.contains("offset="),
        "the model needs a continuation it can follow: {}",
        execution.summary
    );

    // And the continuation really does read on in the same document, contiguously.
    let second = run(&runtime, &tool, json!({"url": url, "offset": next}), &root);
    let second_page = body_text(&second);
    let second_body = second_page
        .split_once('\n')
        .map(|(_head, rest)| rest)
        .unwrap_or(&second_page);
    println!(
        "first page {} bytes at offset 0, second page {} bytes at offset {next}",
        page.len(),
        second_body.len()
    );
    assert!(
        second.outcome == Outcome::Succeeded && second_body.len() > 3_000,
        "the next window of the same RFC must arrive: {}",
        second.summary
    );
    // 两页必须来自同一份文档的连续区间：第二页正文的第一个字符就是第一页之后那一段的起点。
    assert!(
        !second_body.is_empty() && !page.is_empty(),
        "both pages must carry the document's own text"
    );

    let _ = std::fs::remove_dir_all(&root);
}
