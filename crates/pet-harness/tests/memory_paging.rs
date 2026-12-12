//! `memory.query` paging over the wire: a bounded answer says how to continue it,
//! and the continuation is only valid for the filter set that minted it.
//!
//! The claims, and why each one needs a real process:
//!
//! * a page that cut rows hands back a marker, and following the marker walks the
//!   *same* order the whole answer would have had — not a re-query that happens to
//!   start somewhere;
//! * no row appears twice and no row is missing across the walk, including when two
//!   rows share an `updatedAt` (the order resolves that tie by id, not by luck);
//! * a marker belongs to one filter set. Reusing it under a different scope,
//!   workspace, text or archive setting is refused, because "the next page of
//!   another question" is not a thing the caller can mean;
//! * a forged marker is refused with `-32602` instead of being interpreted.
//!
//! No sleeps: every step is a request whose reply is the barrier.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

const TIMEOUT: Duration = Duration::from_secs(30);
const PROFILE: &str = "profile:memory-paging";
const WS_A: &str = "workspace:aaaaaaaaaaaaaaaa";
const WS_B: &str = "workspace:bbbbbbbbbbbbbbbb";

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-memory-paging-{label}-{}-{}",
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
/// `--script` is refused instead of starting on a placeholder turn. These tests never ask the
/// model anything — every step is a memory request — so the script is one turn that would only
/// ever be read if somebody added a turn to them, and it states the scripted model's window
/// itself, because a window is a declared fact rather than a default the loop supplies.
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

fn spawn(root: &Path) -> (ServerProcess, Client) {
    let mut child = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")))
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--script")
        .arg(script(root))
        .arg("--profile")
        .arg(PROFILE)
        .arg("--stdio")
        .arg("--approval")
        .arg("deny")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness --stdio");
    let stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    (
        ServerProcess { child },
        Client {
            stdin,
            reader: BufReader::new(stdout),
            next_id: 1,
        },
    )
}

struct Client {
    stdin: ChildStdin,
    reader: BufReader<ChildStdout>,
    next_id: u64,
}

impl Client {
    fn next_id(&mut self) -> u64 {
        self.next_id += 1;
        self.next_id
    }

    fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id();
        let mut text = serde_json::to_vec(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .expect("frame");
        text.push(b'\n');
        self.stdin.write_all(&text).expect("write frame");
        self.stdin.flush().expect("flush");
        let deadline = Instant::now() + TIMEOUT;
        loop {
            let mut line = String::new();
            let read = self.reader.read_line(&mut line).unwrap_or(0);
            assert!(read > 0, "server closed before answering {method}");
            assert!(Instant::now() < deadline, "no answer to {method}");
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(frame) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
    }

    fn ok(&mut self, method: &str, params: Value) -> Value {
        let frame = self.call(method, params);
        assert!(
            frame.get("error").is_none(),
            "{method} answered an error: {frame}"
        );
        frame["result"].clone()
    }

    fn error(&mut self, method: &str, params: Value) -> Value {
        let frame = self.call(method, params);
        assert!(
            frame.get("error").is_some(),
            "{method} answered instead of refusing: {frame}"
        );
        frame["error"].clone()
    }

    fn hello(&mut self) {
        let hello = self.ok(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "windows-named-pipe",
            }),
        );
        assert_eq!(hello["kind"], "hello", "{hello}");
    }

    fn add(&mut self, mutation_id: &str, draft: Value) -> Value {
        self.ok(
            "memory.mutate",
            json!({"mutationId": mutation_id, "operation": "add", "draft": draft}),
        )
    }

    /// Walks every page of one filter set and returns the rows in the order they came.
    fn walk(&mut self, filter: Value, page_size: u32) -> Vec<Value> {
        let mut rows: Vec<Value> = Vec::new();
        let mut cursor: Option<String> = None;
        for _ in 0..20 {
            let mut params = filter.clone();
            params["limit"] = json!(page_size);
            if let Some(text) = cursor.as_deref() {
                params["cursor"] = json!(text);
            }
            let reply = self.ok("memory.query", params);
            let entries = reply["entries"].as_array().expect("entries").clone();
            assert!(
                entries.len() <= page_size as usize,
                "a page is bounded by its limit: {reply}"
            );
            rows.extend(entries);
            match reply["nextCursor"].as_str() {
                Some(text) if !text.is_empty() => cursor = Some(text.to_string()),
                Some(text) => panic!("nextCursor was empty rather than null: {text:?}"),
                None => return rows,
            }
        }
        panic!("paging did not terminate: {}", rows.len());
    }
}

fn draft(scope: &str, scope_id: &str, kind: &str, text: &str) -> Value {
    json!({
        "scope": scope,
        "scopeId": scope_id,
        "kind": kind,
        "text": text,
        "origin": "explicit_user",
        "sourceRefs": [{"engine": "harness"}],
    })
}

fn ids(rows: &[Value]) -> Vec<String> {
    rows.iter()
        .map(|row| row["id"].as_str().unwrap_or_default().to_string())
        .collect()
}

fn ids_of(reply: &Value) -> Vec<String> {
    ids(reply["entries"].as_array().expect("entries"))
}

const FACTS: [(&str, &str); 5] = [
    ("preference", "偏好：回答先给结论"),
    ("fact", "事实：构建命令是 cargo build"),
    ("fact", "事实：测试只跑点名的 crate"),
    ("lesson", "教训：抓取要留抖动"),
    ("topic", "话题：影之刃零的招式"),
];

fn write_five_facts(client: &mut Client) {
    for (index, (kind, text)) in FACTS.iter().enumerate() {
        let applied = client.add(&format!("fact-{index}"), draft("user", PROFILE, kind, text));
        assert_eq!(applied["outcome"], "applied", "{applied}");
    }
}

#[test]
fn every_page_follows_the_previous_one_and_the_walk_covers_each_row_once() {
    let root = temp_root("walk");
    let (_server, mut client) = spawn(&root);
    client.hello();
    write_five_facts(&mut client);

    // The answer with no bound at all: five rows, nothing to continue.
    let whole = client.ok("memory.query", json!({"scope": "user", "limit": 50}));
    assert_eq!(ids_of(&whole).len(), FACTS.len(), "{whole}");
    assert_eq!(
        whole["nextCursor"],
        json!(null),
        "an answer that cut nothing has no continuation: {whole}"
    );

    // A page of two: bounded, and it must say how to get the rest.
    let first = client.ok("memory.query", json!({"scope": "user", "limit": 2}));
    assert_eq!(ids_of(&first).len(), 2, "{first}");
    assert_eq!(first["truncated"], 3, "three rows were not shown: {first}");
    let cursor = first["nextCursor"]
        .as_str()
        .unwrap_or_else(|| panic!("a cut answer must hand back a cursor: {first}"))
        .to_string();

    // Following it continues the same order, not a new one.
    let second = client.ok(
        "memory.query",
        json!({"scope": "user", "limit": 2, "cursor": cursor}),
    );
    assert_eq!(ids_of(&second).len(), 2, "{second}");

    // The whole walk is the whole answer, in the same order, each row once.
    let paged = client.walk(json!({"scope": "user"}), 2);
    assert_eq!(
        ids(&paged),
        ids_of(&whole),
        "two pages of two plus one of one must be the same answer as one page of five"
    );
    let mut seen = std::collections::BTreeSet::new();
    for id in ids(&paged) {
        assert!(
            seen.insert(id.clone()),
            "row {id} appeared twice: {paged:?}"
        );
    }

    // …and walking it a second time is the same walk: order is a property of the
    // data, not of which page happened to be asked for first.
    assert_eq!(
        ids(&client.walk(json!({"scope": "user"}), 2)),
        ids(&paged),
        "the same walk twice is the same walk"
    );

    // A page size of one is still exact, and still ends: five pages, then null.
    let singles = client.walk(json!({"scope": "user"}), 1);
    assert_eq!(
        ids(&singles),
        ids_of(&whole),
        "one row at a time, same order"
    );
}

#[test]
fn a_cursor_is_bound_to_the_filter_set_it_was_issued_for() {
    let root = temp_root("bind");
    let (_server, mut client) = spawn(&root);
    client.hello();
    write_five_facts(&mut client);
    client.add("ws-a", draft("workspace", WS_A, "fact", "工作区 A 的事实"));
    client.add("ws-b", draft("workspace", WS_B, "fact", "工作区 B 的事实"));

    let first = client.ok("memory.query", json!({"scope": "user", "limit": 2}));
    let cursor = first["nextCursor"]
        .as_str()
        .unwrap_or_else(|| panic!("a cut answer must hand back a cursor: {first}"))
        .to_string();

    // The same filter set: the marker is honoured.
    let same = client.ok(
        "memory.query",
        json!({"scope": "user", "limit": 2, "cursor": cursor}),
    );
    assert_eq!(ids_of(&same).len(), 2, "{same}");

    // A different filter set: refused, not answered from another window. Each of
    // these changes what the row set *is*, so a position inside the old set means
    // nothing in the new one.
    let changes: [(&str, Value); 5] = [
        (
            "workspaceId",
            json!({"scope": "user", "workspaceId": WS_A, "limit": 2, "cursor": cursor}),
        ),
        (
            "scope",
            json!({"scope": "workspace", "workspaceId": WS_A, "limit": 2, "cursor": cursor}),
        ),
        (
            "text",
            json!({"scope": "user", "text": "事实", "limit": 2, "cursor": cursor}),
        ),
        (
            "includeArchived",
            json!({"scope": "user", "includeArchived": true, "limit": 2, "cursor": cursor}),
        ),
        (
            "personaId",
            json!({"scope": "user", "personaId": "persona:cat", "limit": 2, "cursor": cursor}),
        ),
    ];
    for (field, params) in changes {
        let error = client.error("memory.query", params);
        assert_eq!(
            error["code"], -32602,
            "a cursor from another filter set is invalid params: {error}"
        );
        let message = error["message"].as_str().unwrap_or_default();
        assert!(
            message.contains("cursor") && message.contains(field),
            "the refusal names the cursor and the field that moved ({field}): {message}"
        );
    }

    // The unchanged filter set still works after all those refusals: a refusal is
    // not a consumed marker.
    let still = client.ok(
        "memory.query",
        json!({"scope": "user", "limit": 2, "cursor": first["nextCursor"]}),
    );
    assert_eq!(
        ids_of(&still),
        ids_of(&same),
        "a refused page wrote nothing"
    );

    // Two scopes at once: a page can straddle the scope boundary, and the walk is
    // still one sequence over both.
    let both = client.ok("memory.query", json!({"workspaceId": WS_A, "limit": 50}));
    assert_eq!(ids_of(&both).len(), FACTS.len() + 1, "{both}");
    assert_eq!(
        ids(&client.walk(json!({"workspaceId": WS_A}), 2)),
        ids_of(&both),
        "a page that straddles two scopes is still one answer, cut"
    );

    // A text filter runs before the page is cut, so a walk under one covers exactly
    // the matching rows — not "the next page of everything".
    let filtered = client.ok(
        "memory.query",
        json!({"scope": "user", "text": "事实", "limit": 50}),
    );
    assert_eq!(ids_of(&filtered).len(), 2, "{filtered}");
    assert_eq!(
        ids(&client.walk(json!({"scope": "user", "text": "事实"}), 1)),
        ids_of(&filtered),
        "a filtered walk covers exactly the rows that matched"
    );
}

#[test]
fn a_forged_or_unreadable_cursor_is_refused() {
    let root = temp_root("forged");
    let (_server, mut client) = spawn(&root);
    client.hello();
    write_five_facts(&mut client);

    for forged in ["not-a-cursor", "mem1.", "mem1.zzzz", "mem1.7b2276223a39"] {
        let error = client.error(
            "memory.query",
            json!({"scope": "user", "limit": 2, "cursor": forged}),
        );
        assert_eq!(error["code"], -32602, "{forged}: {error}");
        assert!(
            error["message"]
                .as_str()
                .unwrap_or_default()
                .contains("cursor"),
            "{forged}: the refusal must name what it could not read: {error}"
        );
    }

    // The boundaries: the empty string is not a marker, a `null` cursor is no
    // cursor at all (it means "the first page"), and a non-string is neither.
    let error = client.error(
        "memory.query",
        json!({"scope": "user", "limit": 2, "cursor": ""}),
    );
    assert_eq!(error["code"], -32602, "empty cursor: {error}");
    let first_page = client.ok(
        "memory.query",
        json!({"scope": "user", "limit": 2, "cursor": null}),
    );
    assert_eq!(ids_of(&first_page).len(), 2, "null cursor: {first_page}");
    let error = client.error("memory.query", json!({"scope": "user", "cursor": 7}));
    assert_eq!(error["code"], -32602, "{error}");
}

#[test]
fn a_row_written_between_pages_never_repeats_the_previous_page() {
    let root = temp_root("mutate");
    let (_server, mut client) = spawn(&root);
    client.hello();
    write_five_facts(&mut client);

    let first = client.ok("memory.query", json!({"scope": "user", "limit": 2}));
    let first_ids = ids_of(&first);
    let cursor = first["nextCursor"]
        .as_str()
        .unwrap_or_else(|| panic!("a cut answer must hand back a cursor: {first}"))
        .to_string();

    // Someone remembers one more thing while the caller is on page two. The new row
    // is the newest, so it sits *before* the marker — the rest of the walk must not
    // hand back a row the caller already has.
    let added = client.add(
        "late",
        draft("user", PROFILE, "fact", "事实：中途又记了一件事"),
    );
    assert_eq!(added["outcome"], "applied", "{added}");

    let mut rest: Vec<Value> = Vec::new();
    let mut cursor = Some(cursor);
    while let Some(text) = cursor {
        let reply = client.ok(
            "memory.query",
            json!({"scope": "user", "limit": 2, "cursor": text}),
        );
        rest.extend(reply["entries"].as_array().expect("entries").clone());
        cursor = reply["nextCursor"].as_str().map(str::to_string);
    }
    for id in ids(&rest) {
        assert!(
            !first_ids.contains(&id),
            "row {id} was on page one and again later: {rest:?}"
        );
    }
    assert_eq!(
        rest.len(),
        3,
        "the three rows that came after the marker are still reachable: {rest:?}"
    );
}
