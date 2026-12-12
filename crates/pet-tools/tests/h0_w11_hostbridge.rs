//! W11-WEBBRIDGE: the default search engine really works, and only a `via:"host"` declaration
//! can turn an engine this build cannot speak into a scraping call.
//!
//! `H0-SOL-RULING-2026-11-16.md` ③, and the product's own facts: the default engine is `baidu`
//! (free, no key, read from a results page) and the product **already** searches with it in its
//! chat window. The Harness refusing that path meant the same user, in the same product, could
//! search in one window and not in the other. What this file pins down:
//!
//! * **An undeclared `via` keeps yesterday's refusal, word for word.** A declaration that merely
//!   names `baidu` must never be read as "run a scraper": that would upgrade every existing
//!   declaration into a capability nobody asked for.
//! * **A host declaration is argv, no key, no endpoint.** A results-page engine needs no secret,
//!   so naming one is refused; an endpoint would be a second copy of a fact the host owns.
//! * **The helper is a real process with a real deadline and a real tree.** It gets the
//!   `exec.run` allow-list (`exec_env`) and nothing else; on cancel or deadline the whole tree is
//!   stopped, so no query stays in flight after the turn ends.
//! * **The five outcomes stay five.** `results` / `empty` / `blocked` / `parse_error` /
//!   `network_error` arrive as different facts; a page that changed shape is a failure, never
//!   "no results".
//!
//! The fake helper is a `.cmd` that echoes a canned reply (or dumps its argv / environment to a
//! file), so the process boundary under test is a real one on this platform. The product's real
//! helper is exercised end-to-end by `D:/dsh-pet-wt-main/tests/test_host_services_bridge.py`
//! (real subprocess, controlled local HTML, only the transport boundary replaced).

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::CancelToken;
use pet_tools::host::{HostSearch, HostTools, SearchSource, HOST_SEARCH_ENGINES, HOST_TOOLS_ENV};
use pet_tools::web::{HOST_SEARCH_TIMEOUT_MIN_MS, WEB_SEARCH_TOOL};
use pet_tools::{HostWiring, WebSearch};

// ---------------------------------------------------------------- helpers

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w11-{label}-{}-{}",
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

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:w11")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

fn run(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    args: Value,
    root: &Path,
) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root, "operation:w11");
    let prepared = tool.prepare(&args, &ctx).expect("prepare");
    runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))
}

fn body_text(execution: &pet_kernel::ports::ToolExecution) -> String {
    execution
        .output
        .as_ref()
        .map(|bytes| String::from_utf8_lossy(bytes).to_string())
        .unwrap_or_default()
}

fn facts_of(execution: &pet_kernel::ports::ToolExecution) -> Value {
    execution.details.clone().unwrap_or(Value::Null)
}

/// Writes a `.cmd` helper and returns the argv that runs it.
///
/// The command is `cmd /c <file>`: a real second process, started the way any declared helper
/// would be. `%*` is not used — the request travels as the last two argv elements, which is what
/// the helper protocol says.
#[cfg(windows)]
fn helper_script(dir: &Path, name: &str, body: &str) -> Vec<String> {
    let path = dir.join(format!("{name}.cmd"));
    std::fs::write(&path, format!("@echo off\r\n{body}\r\n")).expect("write helper");
    vec![
        "cmd".to_string(),
        "/c".to_string(),
        path.to_string_lossy().to_string(),
    ]
}

#[cfg(windows)]
fn helper_echoing(dir: &Path, name: &str, reply: &Value) -> Vec<String> {
    // `echo` prints its argument verbatim; the reply is one line of JSON with no `|`, `<`, `>`
    // or `%` in it, so nothing in it is a cmd metacharacter.
    let line = reply.to_string();
    assert!(
        !line.contains('|') && !line.contains('<') && !line.contains('>') && !line.contains('%'),
        "the canned reply must not carry a cmd metacharacter: {line}"
    );
    helper_script(dir, name, &format!("echo {line}"))
}

fn host_declaration(engine: &str, command: &[String]) -> Value {
    json!({
        "webSearch": {
            "backend": engine,
            "via": "host",
            "hostCommand": command,
            "maxResults": 5,
            "timeoutMs": 20_000,
            "fallback": true,
        }
    })
}

fn parse_host(declaration: &Value) -> HostTools {
    HostTools::parse(Some(&declaration.to_string()))
}

fn declared_args(command: &[String]) -> (String, String, usize, u64, bool) {
    let declaration = json!({
        "webSearch": {
            "backend": "baidu",
            "via": "host",
            "hostCommand": command,
            "maxResults": 7,
            "timeoutMs": 5_000,
            "fallback": true,
        }
    });
    let host = parse_host(&declaration);
    match host.web_search.expect("a host declaration is usable") {
        SearchSource::Host(host) => (
            host.engine,
            host.command.first().cloned().unwrap_or_default(),
            host.max_results,
            host.timeout_ms,
            host.fallback,
        ),
        other => panic!("a via:host declaration must land on the host wire: {other:?}"),
    }
}

// ---------------------------------------------------------------- C7: the old refusal

#[test]
fn a_scrape_engine_without_via_is_refused_in_the_words_this_build_has_always_used() {
    // C7: the declaration that used to be refused must keep being refused, byte for byte. The
    // alternative — accepting it because the engine is now reachable — would silently upgrade
    // every declaration written before this build into a scraping call.
    let host = parse_host(
        &json!({"webSearch": {"backend": "baidu", "endpoint": "https://www.baidu.com/s"}}),
    );
    assert!(host.web_search.is_none(), "{:?}", host.web_search);
    let reason = host
        .web_search_problem
        .clone()
        .expect("a refusal has a reason");
    assert_eq!(
        reason,
        "webSearch names the backend \"baidu\", which this build cannot speak. It speaks \
         tavily, bocha, searxng, deepseek: backends that answer JSON with a contract. A results \
         page that has to be scraped is not offered, because it would silently start returning \
         nothing the day the page changes",
        "the refusal text is part of the contract"
    );
    for engine in HOST_SEARCH_ENGINES {
        let host = parse_host(
            &json!({"webSearch": {"backend": engine, "endpoint": "https://example.com/s"}}),
        );
        assert!(
            host.web_search.is_none(),
            "{engine} without via must stay refused"
        );
        assert!(
            host.web_search_problem
                .as_deref()
                .unwrap_or_default()
                .contains("which this build cannot speak"),
            "{engine}: {:?}",
            host.web_search_problem
        );
    }
    // And the tool really is absent from the table, not merely unused.
    let root = temp_dir("c7-absent");
    let registry = pet_tools::registry_with_host(&root, HostWiring::declared(&host));
    assert!(
        registry.get(WEB_SEARCH_TOOL).is_none(),
        "{:?}",
        registry.names()
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_host_declaration_puts_the_search_tool_in_the_table_where_before_there_was_none() {
    // C1 on the Harness side: the same engine name, now reachable, without any key.
    let root = temp_dir("c1-present");
    let declaration = host_declaration("baidu", &helper_argv_for_declaration());
    let host = parse_host(&declaration);
    assert!(
        host.web_search_problem.is_none(),
        "{:?}",
        host.web_search_problem
    );
    assert!(host.web_search.is_some());
    let registry = pet_tools::registry_with_host(&root, HostWiring::declared(&host));
    assert!(
        registry.get(WEB_SEARCH_TOOL).is_some(),
        "the declared engine must reach the tool table: {:?}",
        registry.names()
    );
    let _ = std::fs::remove_dir_all(&root);
}

fn helper_argv_for_declaration() -> Vec<String> {
    vec!["cmd".to_string(), "/c".to_string(), "echo.cmd".to_string()]
}

// ---------------------------------------------------------------- what a host declaration may say

#[test]
fn an_unknown_via_is_refused_and_names_what_this_build_knows() {
    let host = parse_host(&json!({"webSearch": {"backend": "baidu", "via": "sidecar"}}));
    assert!(host.web_search.is_none());
    let reason = host.web_search_problem.expect("reason");
    assert!(reason.contains("sidecar"), "{reason}");
    assert!(reason.contains("host"), "{reason}");
    assert!(reason.contains("tavily"), "{reason}");
}

#[test]
fn a_json_backend_may_not_be_declared_as_a_host_job() {
    // A working path must not be replaced by a second implementation: `tavily` answers JSON with
    // a contract, and this build calls it itself.
    for engine in ["tavily", "bocha", "deepseek", "searxng"] {
        let host = parse_host(&json!({
            "webSearch": {"backend": engine, "via": "host",
                          "hostCommand": ["cmd", "/c", "x.cmd"]}
        }));
        assert!(host.web_search.is_none(), "{engine}: {:?}", host.web_search);
        let reason = host.web_search_problem.unwrap_or_default();
        assert!(
            reason.contains("answers JSON with a contract"),
            "{engine}: {reason}"
        );
    }
}

#[test]
fn an_engine_this_build_cannot_serve_that_way_is_refused() {
    let host = parse_host(&json!({
        "webSearch": {"backend": "yandex", "via": "host", "hostCommand": ["cmd", "/c", "x.cmd"]}
    }));
    assert!(host.web_search.is_none());
    let reason = host.web_search_problem.unwrap_or_default();
    for engine in HOST_SEARCH_ENGINES {
        assert!(
            reason.contains(engine),
            "the refusal must name a usable engine: {reason}"
        );
    }
}

#[test]
fn a_host_declaration_may_not_carry_a_key_or_an_endpoint() {
    for extra in [
        json!({"apiKeyEnv": "PET_WEB_SEARCH_API_KEY"}),
        json!({"endpoint": "https://www.baidu.com/s"}),
    ] {
        let mut declaration = host_declaration("baidu", &helper_argv_for_declaration());
        let object = declaration["webSearch"].as_object_mut().expect("object");
        for (key, value) in extra.as_object().expect("object") {
            object.insert(key.clone(), value.clone());
        }
        let host = parse_host(&declaration);
        assert!(host.web_search.is_none(), "{extra} must be refused");
        let reason = host.web_search_problem.unwrap_or_default();
        assert!(!reason.is_empty(), "{extra}: a refusal needs a reason");
    }
}

#[test]
fn the_command_is_argv_and_nothing_is_dropped_or_re_split() {
    // A missing command, a non-array, an empty element: each is a declaration this build cannot
    // honour. None of them may become "start whatever is left".
    for broken in [
        json!({"webSearch": {"backend": "baidu", "via": "host"}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": "cmd /c x.cmd"}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": []}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["", "x"]}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["cmd", 7]}}),
    ] {
        let host = parse_host(&broken);
        assert!(host.web_search.is_none(), "{broken} must be refused");
        assert!(
            host.web_search_problem.as_deref().unwrap_or_default().len() > 10,
            "{broken}: a refusal must say why"
        );
    }
}

#[test]
fn the_deadline_floor_and_the_result_cap_are_refused_rather_than_silently_raised() {
    for broken in [
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["cmd"],
                             "timeoutMs": HOST_SEARCH_TIMEOUT_MIN_MS - 1}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["cmd"],
                             "maxResults": 0}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["cmd"],
                             "maxResults": 11}}),
        json!({"webSearch": {"backend": "baidu", "via": "host", "hostCommand": ["cmd"],
                             "fallback": "yes"}}),
    ] {
        let host = parse_host(&broken);
        assert!(host.web_search.is_none(), "{broken} must be refused");
    }
    let (_, _, max_results, timeout_ms, fallback) =
        declared_args(&["cmd".to_string(), "/c".to_string(), "x.cmd".to_string()]);
    assert_eq!(max_results, 7);
    assert_eq!(timeout_ms, 5_000);
    assert!(fallback, "the host said it may use its spare engine");
}

#[test]
fn every_host_engine_is_listed_exactly_once_and_nowhere_else() {
    assert_eq!(HOST_SEARCH_ENGINES, &["baidu", "bing", "duckduckgo"]);
    // The JSON backends must not have become "host-servable" by accident.
    for engine in pet_tools::web::SearchBackendKind::supported() {
        assert!(
            !HOST_SEARCH_ENGINES.contains(engine),
            "{engine} is a JSON backend and must stay off the host list"
        );
    }
    assert_eq!(HOST_TOOLS_ENV, "PET_HARNESS_HOST_TOOLS");
}

// ---------------------------------------------------------------- the helper really runs

#[cfg(windows)]
#[test]
fn a_host_search_runs_the_declared_helper_and_reports_its_results() {
    let root = temp_dir("host-results");
    let reply = json!({
        "version": 1,
        "requestId": "any",
        "operation": "search",
        "ok": true,
        "outcome": "results",
        "engine": "baidu",
        "engineUsed": "baidu",
        "fallbackFrom": null,
        "results": [
            {"title": "小组件文档", "url": "https://www.example.com/docs/widget",
             "snippet": "安装与配置说明"},
            {"title": "发布说明 4.5", "url": "https://www.example.org/release/notes",
             "snippet": "本轮新增的能力"}
        ],
        "attempts": [{"engine": "baidu", "outcome": "results", "reason": ""}],
        "elapsedMs": 42,
        "reason": ""
    });
    let command = helper_echoing(&root, "ok", &reply);
    let host = HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 20_000,
        fallback: true,
    };
    let tool = WebSearch::from_host(host);
    let runtime = runtime();
    let execution = run(&runtime, &tool, json!({"query": "小组件 文档"}), &root);

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let text = body_text(&execution);
    assert!(text.contains("example.com"), "{text}");
    assert!(text.contains("小组件文档"), "{text}");
    let details = facts_of(&execution);
    assert_eq!(details["backend"]["via"], "host", "{details}");
    assert_eq!(details["backend"]["kind"], "baidu", "{details}");
    assert_eq!(details["request"]["engineUsed"], "baidu", "{details}");
    assert_eq!(details["request"]["outcome"], "results", "{details}");
    assert_eq!(details["emptyReason"], Value::Null, "{details}");
    assert_eq!(
        details["scoreFloor"],
        Value::Null,
        "a results page reports no scores"
    );
    assert_eq!(
        details["dropped"],
        Value::Null,
        "nothing may be dropped without scores"
    );
    let rows = details["results"].as_array().cloned().unwrap_or_default();
    assert_eq!(rows.len(), 2, "{details}");
    assert_eq!(rows[0]["sourceId"], "s1", "{details}");
    assert!(execution.summary.contains("baidu"), "{}", execution.summary);
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn the_helper_is_told_the_engine_the_user_chose_and_nothing_else() {
    // What travels to the helper: the engine, the limit, the deadline and the host's own
    // fallback policy. Nothing else — in particular no key.
    let root = temp_dir("host-request");
    let dump = root.join("request.txt");
    let reply = json!({"outcome": "empty", "engine": "baidu", "results": [], "attempts": [],
                       "elapsedMs": 1, "reason": ""});
    let command = helper_script(
        &root,
        "dump",
        &format!("echo %* > \"{}\"\r\necho {}", dump.to_string_lossy(), reply),
    );
    let host = HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 4,
        timeout_ms: 9_000,
        fallback: true,
    };
    let tool = WebSearch::from_host(host);
    let runtime = runtime();
    let execution = run(&runtime, &tool, json!({"query": "谁能搜"}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let asked = std::fs::read_to_string(&dump)
        .expect("the helper wrote what it was asked")
        // `cmd` echoes Windows-quoted argv, so the quotes come back escaped; what the protocol
        // carried is the unescaped text.
        .replace("\\\"", "\"");
    assert!(asked.contains("--request"), "{asked}");
    assert!(asked.contains("\"engine\":\"baidu\""), "{asked}");
    assert!(asked.contains("\"allowFallback\":true"), "{asked}");
    assert!(asked.contains("\"limit\":4"), "{asked}");
    assert!(asked.contains("\"timeoutMs\":9000"), "{asked}");
    assert!(asked.contains("谁能搜"), "{asked}");
    // empty is an answer, not a failure — and it is not "results".
    let details = facts_of(&execution);
    assert_eq!(details["request"]["outcome"], "empty", "{details}");
    assert_eq!(details["emptyReason"], "no_results", "{details}");
    assert!(
        execution.summary.contains("no results"),
        "{}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn a_blocked_engine_and_a_reshaped_page_are_failures_and_never_zero_results() {
    let root = temp_dir("host-blocked");
    let runtime = runtime();
    for (outcome, reason) in [
        ("blocked", "百度要求人机验证，请稍后再试"),
        (
            "parse_error",
            "结果页上有 4 个结果容器，但解析器一条也没读出来",
        ),
        ("network_error", "网络连接失败：timed out"),
    ] {
        let reply = json!({
            "outcome": outcome, "engine": "baidu", "engineUsed": null, "fallbackFrom": null,
            "results": [], "attempts": [{"engine": "baidu", "outcome": outcome, "reason": reason}],
            "elapsedMs": 3, "reason": reason,
        });
        let command = helper_echoing(&root, outcome, &reply);
        let tool = WebSearch::from_host(HostSearch {
            engine: "baidu".to_string(),
            command,
            max_results: 5,
            timeout_ms: 20_000,
            fallback: false,
        });
        let execution = run(&runtime, &tool, json!({"query": "x"}), &root);
        assert_eq!(
            execution.outcome,
            Outcome::Failed,
            "{outcome}: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains(reason),
            "{outcome}: {}",
            execution.summary
        );
        let details = facts_of(&execution);
        assert_eq!(details["backend"]["outcome"], outcome, "{details}");
        assert_eq!(
            details["results"].as_array().map(Vec::len),
            Some(0),
            "a failure reports no results: {details}"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn the_spare_engine_is_named_in_the_answer_instead_of_being_swapped_silently() {
    let root = temp_dir("host-fallback");
    let reply = json!({
        "outcome": "results", "engine": "baidu", "engineUsed": "duckduckgo",
        "fallbackFrom": "baidu",
        "results": [{"title": "备用引擎的答案", "url": "https://www.example.com/ddg",
                     "snippet": "s"}],
        "attempts": [{"engine": "baidu", "outcome": "blocked", "reason": "验证"},
                     {"engine": "duckduckgo", "outcome": "results", "reason": ""}],
        "elapsedMs": 9, "reason": ""
    });
    let command = helper_echoing(&root, "fallback", &reply);
    let tool = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 20_000,
        fallback: true,
    });
    let runtime = runtime();
    let execution = run(&runtime, &tool, json!({"query": "x"}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = facts_of(&execution);
    assert_eq!(details["request"]["engineUsed"], "duckduckgo", "{details}");
    assert_eq!(details["request"]["fallbackFrom"], "baidu", "{details}");
    assert_eq!(
        details["request"]["attempts"].as_array().map(Vec::len),
        Some(2),
        "{details}"
    );
    assert!(
        execution.summary.contains("duckduckgo") && execution.summary.contains("baidu"),
        "both engines must be named: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn a_helper_that_speaks_something_else_is_a_failure_not_an_empty_search() {
    let root = temp_dir("host-garbage");
    let runtime = runtime();
    for body in ["echo not-json", "echo {\"outcome\":\"weird\"}", "exit /b 3"] {
        let command = helper_script(&root, &format!("bad{}", body.len()), body);
        let tool = WebSearch::from_host(HostSearch {
            engine: "baidu".to_string(),
            command,
            max_results: 5,
            timeout_ms: 20_000,
            fallback: false,
        });
        let execution = run(&runtime, &tool, json!({"query": "x"}), &root);
        assert_eq!(
            execution.outcome,
            Outcome::Failed,
            "{body}: {}",
            execution.summary
        );
        assert!(
            !execution.summary.is_empty(),
            "{body}: a failure has to say what happened"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn a_helper_that_never_answers_is_stopped_and_the_deadline_is_stated() {
    let root = temp_dir("host-timeout");
    // ~4 s of nothing, with a 1 s deadline: the helper is still running when the tool gives up.
    let command = helper_script(&root, "slow", "ping -n 5 127.0.0.1 > nul\r\necho done");
    let tool = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 1_000,
        fallback: false,
    });
    let runtime = runtime();
    let started = std::time::Instant::now();
    let execution = run(&runtime, &tool, json!({"query": "x"}), &root);
    let elapsed = started.elapsed();
    assert_eq!(execution.outcome, Outcome::Failed, "{}", execution.summary);
    assert_eq!(
        execution.error_class,
        Some(pet_kernel::event::ErrorClass::Timeout),
        "{}",
        execution.summary
    );
    assert!(execution.summary.contains("1000"), "{}", execution.summary);
    assert!(
        elapsed < std::time::Duration::from_secs(4),
        "the helper must be stopped, not waited for: {elapsed:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn a_cancelled_turn_never_starts_the_helper() {
    let root = temp_dir("host-cancel");
    let marker = root.join("started.txt");
    let command = helper_script(
        &root,
        "marker",
        &format!("echo started > \"{}\"", marker.to_string_lossy()),
    );
    let tool = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 20_000,
        fallback: false,
    });
    let runtime = runtime();
    let ctx = context(&root, "operation:w11-cancel");
    let prepared = tool.prepare(&json!({"query": "x"}), &ctx).expect("prepare");
    let cancel = CancelToken::new();
    cancel.cancel("test", "now");
    let execution = runtime.block_on(tool.execute(&prepared, ctx, cancel));
    assert_eq!(
        execution.outcome,
        Outcome::NotStarted,
        "{}",
        execution.summary
    );
    assert!(
        !marker.exists(),
        "a cancelled turn must not have started the helper at all"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[test]
fn the_helper_does_not_inherit_the_harness_environment() {
    // The same allow-list `exec.run` uses: platform basics, and no credential-shaped name. A
    // host helper has no business holding the provider key.
    let root = temp_dir("host-env");
    let dump = root.join("env.txt");
    std::env::set_var("W11_HOST_MUST_NOT_SEE_THIS_KEY", "w11-secret-value");
    let reply = json!({"outcome": "empty", "engine": "baidu", "results": [], "attempts": [],
                       "elapsedMs": 1, "reason": ""});
    let command = helper_script(
        &root,
        "env",
        &format!("set > \"{}\"\r\necho {}", dump.to_string_lossy(), reply),
    );
    let tool = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 20_000,
        fallback: false,
    });
    let runtime = runtime();
    let execution = run(&runtime, &tool, json!({"query": "x"}), &root);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let seen = std::fs::read_to_string(&dump).unwrap_or_default();
    assert!(
        !seen.is_empty(),
        "the helper did not report its environment"
    );
    assert!(!seen.contains("w11-secret-value"), "{seen}");
    assert!(
        !seen
            .to_ascii_uppercase()
            .contains("W11_HOST_MUST_NOT_SEE_THIS_KEY"),
        "{seen}"
    );
    // The platform basics are there — otherwise the helper could not have started at all.
    assert!(seen.to_ascii_uppercase().contains("PATH="), "{seen}");
    std::env::remove_var("W11_HOST_MUST_NOT_SEE_THIS_KEY");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_description_says_whose_implementation_searches() {
    let tool = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command: vec!["cmd".to_string(), "/c".to_string(), "x.cmd".to_string()],
        max_results: 5,
        timeout_ms: 20_000,
        fallback: false,
    });
    let description = tool.descriptor().description;
    assert!(description.contains("baidu"), "{description}");
    assert!(
        description.contains("the product's own implementation"),
        "the model must be able to tell who ran the search: {description}"
    );
    assert!(
        description.contains("the query leaves this machine"),
        "a search sends the words somewhere; the description has to say so: {description}"
    );
}

// ---------------------------------------------------------------- C3: the citation closes

/// A one-page HTTP server on loopback: enough to prove a URL the *host* returned is a URL this
/// build can read back. `web.fetch` is unchanged by this lane, so what is under test here is
/// that the two tools meet on a real address instead of on a claim.
#[cfg(windows)]
fn serve_one_page(body: &'static str) -> String {
    use std::io::{Read, Write};
    use std::net::TcpListener;

    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let addr = listener.local_addr().expect("addr");
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let mut chunk = [0u8; 4096];
            let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(5)));
            let _ = stream.read(&mut chunk);
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n\
                 Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(response.as_bytes());
            let _ = stream.flush();
        }
    });
    format!("http://{addr}/page")
}

#[cfg(windows)]
#[test]
fn a_url_the_host_returned_is_a_url_web_fetch_can_actually_read() {
    // C3：搜到结果之后，拿其中一条去读原文。宿主给的 URL 与 web.fetch 读的地址必须是同一
    // 个东西——否则引用永远核不了。
    let root = temp_dir("host-c3");
    let page = serve_one_page(
        "<html><head><title>页面标题</title></head><body><p>这是原文的正文。</p></body></html>",
    );
    let reply = json!({
        "outcome": "results", "engine": "baidu", "engineUsed": "baidu", "fallbackFrom": null,
        "results": [{"title": "原文页", "url": page, "snippet": "摘要"}],
        "attempts": [{"engine": "baidu", "outcome": "results", "reason": ""}],
        "elapsedMs": 5, "reason": ""
    });
    let command = helper_echoing(&root, "c3", &reply);
    let search = WebSearch::from_host(HostSearch {
        engine: "baidu".to_string(),
        command,
        max_results: 5,
        timeout_ms: 20_000,
        fallback: false,
    });
    let runtime = runtime();
    let found = run(&runtime, &search, json!({"query": "原文"}), &root);
    assert_eq!(found.outcome, Outcome::Succeeded, "{}", found.summary);
    let url = facts_of(&found)["results"][0]["url"]
        .as_str()
        .expect("the search names the address it found")
        .to_string();
    assert_eq!(url, page);

    // The reader this build already had, pointed at the address the search returned.
    let fetch = pet_tools::web::WebFetch::default();
    let read = run(&runtime, &fetch, json!({"url": url}), &root);
    assert_eq!(read.outcome, Outcome::Succeeded, "{}", read.summary);
    let text = body_text(&read);
    assert!(
        text.contains("这是原文的正文"),
        "the citation did not close: {text}"
    );
    assert!(text.contains("页面标题"), "{text}");
    let _ = std::fs::remove_dir_all(&root);
}
