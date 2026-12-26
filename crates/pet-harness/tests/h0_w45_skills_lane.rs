//! W45-SKILLS-LANE: one home for a skill's on/off switch.
//!
//! The user-facing defect this file exists for: the settings page writes a switch into
//! `skills.json`, and the model's side of the same question was answered from somewhere else, so
//! "I turned it off" and "the model can still use it" were both true at once. The design doc
//! requires exactly one home for that decision (`FEIYU-T0-AGENT-DESIGN.md` §15.6 #11: 启停有两个家).
//!
//! These tests drive the real `Harness` (real store, real turn driver, real tool registry, real
//! files on disk) and assert on the bytes the model was actually sent — the same evidence shape
//! `h0_cap2.rs` uses for the capability tables. The declaration is handed over directly as
//! `HarnessConfig::host_tools` instead of through the process environment, which is the field
//! `main.rs` fills from `PET_HOST_TOOLS`; the content is the text the product builds.
//!
//! The four claims, in the order a user meets them:
//!
//! 1. a skill the user switched off in the page is off for the model (list says `disabled`,
//!    `skill.read` refuses) — this is the one that was broken;
//! 2. a skill the model switched off lands in the page's own file, so the page shows it on the
//!    next scan (the other direction of the same two homes);
//! 3. a switch the *user* set cannot be turned back on by the model — the design's standing rule
//!    (用户主动关闭的能力不能被模型打开);
//! 4. both directions survive a restart of the engine, because the answer lives in the file and
//!    not in anything this process remembers.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{ModelCapabilities, ModelLimits};
use pet_kernel::{AcceptOutcome, Identity};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_rpc::Backend as _;

const PROFILE: &str = "profile:skills-lane";
const INSTANCE: &str = "instance:skills-lane";

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        branch,
    )
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w45-skills-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// The user's side: the file the settings page writes and reads
// ---------------------------------------------------------------------------

/// The page's own file, written the way `skill_catalog._write_store` writes it
/// (`{"version": 1, "disabled": [...]}`, sorted, deduped).
fn write_page_state(state_dir: &Path, disabled: &[&str]) {
    std::fs::create_dir_all(state_dir).expect("state dir");
    let mut names: Vec<String> = disabled.iter().map(|name| name.to_string()).collect();
    names.sort();
    names.dedup();
    let document = json!({"version": 1, "disabled": names});
    std::fs::write(
        state_dir.join("skills.json"),
        serde_json::to_string_pretty(&document).expect("json"),
    )
    .expect("skills.json");
}

/// What the page would show after its next scan: the names in its own file.
fn page_state(state_dir: &Path) -> Vec<String> {
    let text = std::fs::read_to_string(state_dir.join("skills.json")).unwrap_or_default();
    let Ok(value) = serde_json::from_str::<Value>(&text) else {
        return Vec::new();
    };
    value
        .get("disabled")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

/// The declaration the product writes into the child environment
/// (`harness_session.host_tools_declaration` → `PET_HOST_TOOLS`): the same section, the same
/// three keys, the state file included.
fn product_declaration(state_dir: &Path, workspace: &Path, disabled: &[&str]) -> String {
    json!({
        "skills": {
            "sources": [
                {"kind": "user", "path": state_dir.join("skills").display().to_string()},
                {"kind": "workspace", "path": workspace.join(".agents").join("skills").display().to_string()},
            ],
            "disabled": disabled,
            "stateFile": state_dir.join("skills.json").display().to_string(),
        }
    })
    .to_string()
}

fn write_skill(workspace: &Path, name: &str, front: &str, body: &str) {
    let dir = workspace.join(".agents").join("skills").join(name);
    std::fs::create_dir_all(&dir).expect("skill dir");
    std::fs::write(dir.join("SKILL.md"), format!("---\n{front}\n---\n\n{body}")).expect("skill");
}

// ---------------------------------------------------------------------------
// The model's side: a loopback model that answers SSE and records what it was sent
// ---------------------------------------------------------------------------

type Reply = Arc<dyn Fn(usize, &str) -> String + Send + Sync>;

struct Endpoint {
    base_url: String,
}

impl Endpoint {
    async fn start(reply: Reply) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let counter = Arc::new(AtomicUsize::new(0));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = counter.fetch_add(1, Ordering::SeqCst);
                let reply = Arc::clone(&reply);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    let payload = reply(index, &body);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                        payload.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
        }
    }

    fn provider(&self, limits: ModelLimits) -> Arc<OpenAiCompatProvider> {
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits)
            .with_capabilities(ModelCapabilities::from_limits(limits));
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8_192];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 8 * 1024 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    Some((
        stream,
        String::from_utf8_lossy(&buffer[head_end..]).to_string(),
    ))
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

fn tool_call_body(wire_name: &str, arguments: &Value) -> String {
    let call = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_w45",
                "type": "function",
                "function": {"name": wire_name, "arguments": arguments.to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

fn final_text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-done",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

/// Everything the model was handed in the request: the message contents, unescaped, joined.
///
/// The wire carries tool results as JSON strings inside JSON, so a substring test on the raw body
/// would be a test of the escaping. This reads what the model actually reads.
fn model_saw(body: &str) -> String {
    let Ok(value) = serde_json::from_str::<Value>(body) else {
        return String::new();
    };
    let mut text = String::new();
    let Some(messages) = value.get("messages").and_then(Value::as_array) else {
        return text;
    };
    for message in messages {
        match message.get("content") {
            Some(Value::String(content)) => {
                text.push_str(content);
                text.push('\n');
            }
            Some(Value::Array(parts)) => {
                for part in parts {
                    if let Some(chunk) = part.get("text").and_then(Value::as_str) {
                        text.push_str(chunk);
                        text.push('\n');
                    }
                }
            }
            _ => {}
        }
    }
    text
}

/// The whole conversation the model saw by the time request `index` was made.
fn seen_by(seen: &[String], index: usize) -> String {
    seen.get(index).cloned().unwrap_or_default()
}

// ---------------------------------------------------------------------------
// A real harness on a temp root
// ---------------------------------------------------------------------------

fn open_harness(
    root: &Path,
    provider: Arc<dyn pet_kernel::Provider>,
    host_tools: Option<String>,
) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    config.loop_config.max_output_tokens = Some(400);
    // The declaration the product writes into the child environment, handed over directly so
    // the test does not race on the process environment.
    config.host_tools = host_tools;
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    )
}

/// Opens the harness on `root` while tolerating the previous instance's lease being released.
async fn open_harness_after_restart(
    root: &Path,
    provider: Arc<dyn pet_kernel::Provider>,
    host_tools: Option<String>,
) -> Arc<Harness> {
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = PROFILE.to_string();
        config.instance_id = INSTANCE.to_string();
        config.instance_epoch = 2;
        config.loop_config.max_output_tokens = Some(400);
        config.host_tools = host_tools.clone();
        match Harness::open(config) {
            Ok(harness) => {
                return Arc::new(
                    harness
                        .with_workflow(ApprovalPolicy::Allow)
                        .with_provider(provider),
                )
            }
            Err(error) if Instant::now() < deadline => {
                let _ = error;
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            Err(error) => panic!("the restarted harness could not open the store: {error}"),
        }
    }
}

async fn run_turn(harness: &Arc<Harness>, session: &str, branch: &str, ordinal: usize, text: &str) {
    let identity = identity(session, branch);
    let submission = format!("submission:w45-{ordinal}");
    let payload = json!({"text": text, "verification": null});
    let receipt = match harness.accept(&identity, &submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, &submission, &payload)
        .expect("the turn starts")
        .expect("the harness names its turn");
    let deadline = Instant::now() + Duration::from_secs(60);
    while Instant::now() < deadline {
        if harness.running_turn(session, branch).is_none() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("the branch still claims a running turn");
}

fn limits() -> ModelLimits {
    // Tool schemas alone estimate ~11.1k tokens here. A 16_384 window folds at 12,787 (80% of
    // the window minus 400 reserved output tokens) after two tool results and inserts a summary
    // request into `seen`; 32_768 keeps these scripted turns free of budget compaction.
    ModelLimits::declared(32_768, 400).expect("limits")
}

/// `- release · workspace · disabled · …` vs `- release · workspace · ready · …`: the row the
/// model reads, as a substring that names both the skill and its state.
fn row_says(seen: &str, name: &str, status: &str) -> bool {
    seen.lines().any(|line| {
        line.contains(&format!("- {name} · ")) && line.contains(&format!("· {status} ·"))
    })
}

// ---------------------------------------------------------------------------
// 1. the page's "off" must reach the model
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_skill_the_page_switched_off_is_off_for_the_model() {
    let root = temp_root("page-off");
    let workspace = root.join("workspace");
    let state_dir = root.join("harness");
    write_skill(
        &workspace,
        "release",
        "name: release\ndescription: Cut a release.",
        "# Release\n\n1. Bump the version.",
    );
    // What the user did on the settings page: switched "release" off.
    write_page_state(&state_dir, &["release"]);

    let seen: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded = Arc::clone(&seen);
    let reply: Reply = Arc::new(move |index: usize, body: &str| {
        recorded.lock().expect("seen").push(model_saw(body));
        match index {
            0 => tool_call_body("skill_list", &json!({})),
            1 => tool_call_body("skill_read", &json!({"name": "release"})),
            _ => final_text_body("I cannot read it; the user switched it off"),
        }
    });
    let endpoint = Endpoint::start(reply).await;
    let declaration = product_declaration(&state_dir, &workspace, &["release"]);
    let harness = open_harness(&root, endpoint.provider(limits()), Some(declaration));
    run_turn(
        &harness,
        "session:w45-page-off",
        "branch:main",
        0,
        "cut a release",
    )
    .await;

    let seen = seen.lock().expect("seen").clone();
    assert_eq!(
        seen.len(),
        3,
        "three model requests, with no compaction summary request counted in `seen`"
    );
    // Request 1 carries skill.list's answer; request 2 carries skill.read's answer.
    assert!(
        row_says(&seen_by(&seen, 1), "release", "disabled"),
        "the skill the page switched off must be `disabled` in the model's catalogue, not `ready`:\n{}",
        seen_by(&seen, 1)
    );
    assert!(
        seen_by(&seen, 2).contains("switched off"),
        "reading a skill the user switched off must be refused, and the refusal must say why:\n{}",
        seen_by(&seen, 2)
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. the model's "off" must land in the page's file
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_switch_off_by_the_model_lands_in_the_page_file() {
    let root = temp_root("model-off");
    let workspace = root.join("workspace");
    let state_dir = root.join("harness");
    write_skill(
        &workspace,
        "release",
        "name: release\ndescription: Cut a release.",
        "# Release\n\n1. Bump the version.",
    );
    write_page_state(&state_dir, &[]);

    let reply: Reply = Arc::new(|index: usize, _body: &str| match index {
        0 => tool_call_body(
            "skill_update",
            &json!({"name": "release", "enabled": false}),
        ),
        _ => final_text_body("switched it off"),
    });
    let endpoint = Endpoint::start(reply).await;
    let declaration = product_declaration(&state_dir, &workspace, &[]);
    let harness = open_harness(&root, endpoint.provider(limits()), Some(declaration));
    run_turn(
        &harness,
        "session:w45-model-off",
        "branch:main",
        0,
        "switch it off",
    )
    .await;

    let page = page_state(&state_dir);
    assert!(
        page.iter().any(|name| name == "release"),
        "a switch the model made must be in the file the page reads, so the page shows it on the \
         next scan; the file says {page:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. the user's "off" cannot be undone by the model
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_page_switch_cannot_be_turned_on_by_the_model() {
    let root = temp_root("model-on");
    let workspace = root.join("workspace");
    let state_dir = root.join("harness");
    write_skill(
        &workspace,
        "release",
        "name: release\ndescription: Cut a release.",
        "# Release\n\n1. Bump the version.",
    );
    write_page_state(&state_dir, &["release"]);

    let seen: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded = Arc::clone(&seen);
    let reply: Reply = Arc::new(move |index: usize, body: &str| {
        recorded.lock().expect("seen").push(model_saw(body));
        match index {
            0 => tool_call_body("skill_update", &json!({"name": "release", "enabled": true})),
            1 => tool_call_body("skill_list", &json!({})),
            _ => final_text_body("it is still off"),
        }
    });
    let endpoint = Endpoint::start(reply).await;
    let declaration = product_declaration(&state_dir, &workspace, &["release"]);
    let harness = open_harness(&root, endpoint.provider(limits()), Some(declaration));
    run_turn(
        &harness,
        "session:w45-model-on",
        "branch:main",
        0,
        "turn it on",
    )
    .await;

    let seen = seen.lock().expect("seen").clone();
    assert_eq!(
        seen.len(),
        3,
        "three model requests, with no compaction summary request counted in `seen`"
    );
    assert!(
        row_says(&seen_by(&seen, 2), "release", "disabled"),
        "the model must not be able to switch on what the user switched off:\n{}",
        seen_by(&seen, 2)
    );
    assert!(
        page_state(&state_dir).iter().any(|name| name == "release"),
        "and the user's file must still say off"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. a restart does not bring anything back
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn both_directions_survive_a_restart() {
    let root = temp_root("restart");
    let workspace = root.join("workspace");
    let state_dir = root.join("harness");
    write_skill(
        &workspace,
        "release",
        "name: release\ndescription: Cut a release.",
        "# Release\n\n1. Bump the version.",
    );
    write_page_state(&state_dir, &[]);

    // First engine: the model switches it off.
    let reply: Reply = Arc::new(|index: usize, _body: &str| match index {
        0 => tool_call_body(
            "skill_update",
            &json!({"name": "release", "enabled": false}),
        ),
        _ => final_text_body("switched it off"),
    });
    let endpoint = Endpoint::start(reply).await;
    let first = open_harness(
        &root,
        endpoint.provider(limits()),
        Some(product_declaration(&state_dir, &workspace, &[])),
    );
    run_turn(
        &first,
        "session:w45-restart-a",
        "branch:main",
        0,
        "switch it off",
    )
    .await;
    drop(first);

    // Second engine, a **fresh branch**: the log the first one wrote is not consulted, so the
    // only thing that can still say "off" is the user's own file. The launch declaration is the
    // stale one (`disabled: []`) on purpose: the answer must come from the file, not from the
    // snapshot taken when this process started.
    let seen: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded = Arc::clone(&seen);
    let reply: Reply = Arc::new(move |index: usize, body: &str| {
        recorded.lock().expect("seen").push(model_saw(body));
        match index {
            0 => tool_call_body("skill_list", &json!({})),
            _ => final_text_body("still off"),
        }
    });
    let endpoint = Endpoint::start(reply).await;
    let second = open_harness_after_restart(
        &root,
        endpoint.provider(limits()),
        Some(product_declaration(&state_dir, &workspace, &[])),
    )
    .await;
    run_turn(
        &second,
        "session:w45-restart-b",
        "branch:main",
        1,
        "what is available",
    )
    .await;

    let seen = seen.lock().expect("seen").clone();
    assert!(
        row_says(&seen_by(&seen, 1), "release", "disabled"),
        "a switch made before the restart must still be off in the next engine, in a branch that \
         never recorded it:\n{}",
        seen_by(&seen, 1)
    );
    let _ = std::fs::remove_dir_all(&root);
}
