//! The host's own search implementation, run as a helper process (W11-WEBBRIDGE).
//!
//! `H0-SOL-RULING-2026-11-16.md` ③: the default engine (`baidu`) is free-text and needs no key,
//! and the product already searches with it in its chat window. The Harness refusing that path
//! meant "this window can search, that one cannot" for the same user in the same product. This
//! module is the missing half: the declaration names the engine **and** the command that runs the
//! host's own implementation of it (`pet/assistant/host_services.py`, which calls the same
//! `pet/chat/web_search.py` the chat path uses), and this module runs that command.
//!
//! Four rules, each one a way this goes wrong:
//!
//! * **A declared command is not a new privilege.** The host already owns this process's argv,
//!   environment and store root; naming a helper adds nothing it could not already do. What it
//!   buys is that the scraper stays in **one** place — a second parser here would be the copy
//!   that drifts.
//! * **No shell.** The command is argv; nothing is re-split, quoted or expanded. A shell in
//!   between would make the approved command and the run one two different things.
//! * **Nothing inherited.** The child gets `pet_kernel::exec_env::exec_environment()` (the same
//!   allow-list `exec.run` uses), never the Harness's own environment: a host helper has no
//!   business holding the provider key.
//! * **The tree dies with the call.** The child is created inside a Job Object (Windows) before
//!   it runs, so cancelling or hitting the deadline reaches everything it started — a helper
//!   left running would keep a query in flight after the turn was stopped.
//!
//! The reply is a typed answer, not a string: `results` / `empty` / `blocked` / `parse_error` /
//! `network_error` are five different facts and the tool reports which one it got.

use std::io::Read;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::ErrorClass;
use pet_kernel::CancelToken;

use crate::host::HostSearch;
use crate::process_tree::{Attached, ProcessTree};
use crate::web::SearchHit;

/// The request argument the helper reads (one JSON object; a second one would need a framing
/// protocol for no gain — one call is one search).
pub const HOST_SEARCH_REQUEST_ARG: &str = "--request";

/// Protocol version this build writes. The helper refuses anything else instead of guessing.
pub const HOST_SEARCH_PROTOCOL: u64 = 1;

/// How much of the helper's stdout is read. A reply is titles, URLs and snippets; anything
/// larger than this is not one.
pub const HOST_SEARCH_REPLY_LIMIT_BYTES: usize = 256 * 1024;

/// How much of the helper's stderr is kept for diagnostics.
const HOST_SEARCH_STDERR_LIMIT_BYTES: usize = 8 * 1024;

/// The typed result of one host search.
#[derive(Clone, Debug)]
pub struct HostSearchAnswer {
    /// `results` / `empty` / `blocked` / `parse_error` / `network_error` (the helper's own code).
    pub outcome: String,
    /// The engine the host was asked for (the user's setting).
    pub engine: String,
    /// The engine that actually answered. Differs from `engine` only when the host's own spare
    /// engine took over — which the answer always says out loud.
    pub engine_used: Option<String>,
    pub fallback_from: Option<String>,
    pub hits: Vec<SearchHit>,
    /// Every attempt, in order, with its own outcome and reason (never merged).
    pub attempts: Value,
    pub elapsed_ms: u64,
    pub reason: String,
}

impl HostSearchAnswer {
    pub fn answered(&self) -> bool {
        matches!(self.outcome.as_str(), "results" | "empty")
    }
}

/// A host call that produced no answer at all (the helper could not run, timed out, or said
/// something that is not the protocol).
#[derive(Clone, Debug)]
pub struct HostSearchFailure {
    pub class: ErrorClass,
    pub reason: String,
}

impl HostSearchFailure {
    fn external(reason: impl Into<String>) -> HostSearchFailure {
        HostSearchFailure {
            class: ErrorClass::ExternalError,
            reason: reason.into(),
        }
    }

    fn timed_out(reason: impl Into<String>) -> HostSearchFailure {
        HostSearchFailure {
            class: ErrorClass::Timeout,
            reason: reason.into(),
        }
    }

    fn cancelled(reason: impl Into<String>) -> HostSearchFailure {
        HostSearchFailure {
            class: ErrorClass::Cancelled,
            reason: reason.into(),
        }
    }
}

/// Runs the host's helper for one query and reads its typed answer.
///
/// Blocking on purpose: this is one short-lived process per call, and the caller is a tool
/// `execute` that already owns a cancel token. Doing it on a tokio worker would only add a
/// thread that cannot kill a child tree.
pub fn call(
    host: &HostSearch,
    query: &str,
    cancel: &CancelToken,
) -> Result<HostSearchAnswer, HostSearchFailure> {
    if cancel.is_cancelled() {
        return Err(HostSearchFailure::cancelled(
            "the turn was cancelled before the host search was started",
        ));
    }
    let request = json!({
        "version": HOST_SEARCH_PROTOCOL,
        "requestId": request_id(query),
        "operation": "search",
        "query": query,
        "engine": host.engine,
        "limit": host.max_results,
        "timeoutMs": host.timeout_ms,
        "allowFallback": host.fallback,
    });
    let Some((program, rest)) = host.command.split_first() else {
        return Err(HostSearchFailure::external(
            "web.search: the host declared a search helper with no command; there is nothing to \
             run",
        ));
    };
    let mut command = Command::new(pet_kernel::paths::native_path(program));
    command
        .args(rest)
        .arg(HOST_SEARCH_REQUEST_ARG)
        .arg(request.to_string())
        // Nothing is inherited (the same allow-list `exec.run` uses): a host helper needs the
        // platform basics to start, and it must never see this process's provider key.
        .env_clear()
        .envs(pet_kernel::exec_env::exec_environment())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // The tree is built before the spawn and the child is created suspended, so there is no
    // window in which it — or anything it starts — runs outside the container a kill reaches.
    let (mut tree, tree_unavailable) = ProcessTree::new();
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(ProcessTree::creation_flags());
    }
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            return Err(HostSearchFailure::external(format!(
                "web.search: the host's search helper could not be started ({error}). Nothing was \
                 searched; the command comes from the host's own declaration ({program})"
            )))
        }
    };
    match tree.attach(&child) {
        Ok(Attached::InJob) | Ok(Attached::WithoutJob(_)) => {}
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(HostSearchFailure {
                class: ErrorClass::InternalError,
                reason: format!("{error}; nothing was left running"),
            });
        }
    }

    let readers = (
        child
            .stdout
            .take()
            .map(|pipe| spawn_reader(Box::new(pipe), HOST_SEARCH_REPLY_LIMIT_BYTES)),
        child
            .stderr
            .take()
            .map(|pipe| spawn_reader(Box::new(pipe), HOST_SEARCH_STDERR_LIMIT_BYTES)),
    );

    let started_at = Instant::now();
    let deadline = Duration::from_millis(host.timeout_ms);
    let mut interrupted_for: Option<&'static str> = None;
    let mut exit_code: Option<i32> = None;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                exit_code = status.code();
                break;
            }
            Ok(None) => {}
            Err(error) => {
                let _ = tree.terminate();
                let _ = child.kill();
                let _ = child.wait();
                return Err(HostSearchFailure {
                    class: ErrorClass::InternalError,
                    reason: format!("waiting for the host's search helper failed: {error}"),
                });
            }
        }
        if cancel.is_cancelled() {
            interrupted_for = Some("cancelled");
            break;
        }
        if started_at.elapsed() >= deadline {
            interrupted_for = Some("timeout");
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }

    if interrupted_for.is_some() {
        // Asked of the container, not of the direct child: a helper that started something must
        // not leave it holding the pipe (or the query) after the call is over.
        if tree.job_assigned() {
            tree.terminate();
        } else {
            let _ = child.kill();
        }
        let reap_deadline = Instant::now() + Duration::from_secs(2);
        while Instant::now() < reap_deadline {
            match child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) => std::thread::sleep(Duration::from_millis(20)),
                Err(_) => break,
            }
        }
        let _ = tree.wait_empty();
    }
    let (stdout, _stdout_whole) = match readers.0 {
        Some(reader) => reader.join().unwrap_or_default(),
        None => (Vec::new(), true),
    };
    let (stderr, _stderr_whole) = match readers.1 {
        Some(reader) => reader.join().unwrap_or_default(),
        None => (Vec::new(), true),
    };
    let elapsed_ms = started_at.elapsed().as_millis() as u64;

    match interrupted_for {
        Some("cancelled") => {
            return Err(HostSearchFailure::cancelled(
                "web.search: the turn was cancelled while the host was searching; the helper \
                 was stopped and nothing it found is reported",
            ))
        }
        Some(_) => {
            return Err(HostSearchFailure::timed_out(format!(
                "web.search: the host's search helper did not answer within {} ms (it was \
                 stopped; the engine was {})",
                host.timeout_ms, host.engine
            )))
        }
        None => {}
    }

    if exit_code != Some(0) {
        let detail = tail_text(&stderr, 400);
        return Err(HostSearchFailure::external(format!(
            "web.search: the host's search helper exited with {}{}. {}{}",
            exit_code
                .map(|code| code.to_string())
                .unwrap_or_else(|| "<no exit code>".to_string()),
            if tree_unavailable.is_some() {
                " (its process tree could not be enumerated on this platform)"
            } else {
                ""
            },
            if detail.is_empty() {
                "It wrote nothing to stderr."
            } else {
                "Its own last words: "
            },
            detail
        )));
    }
    parse_reply(&stdout, host, elapsed_ms)
}

fn parse_reply(
    stdout: &[u8],
    host: &HostSearch,
    elapsed_ms: u64,
) -> Result<HostSearchAnswer, HostSearchFailure> {
    let text = String::from_utf8_lossy(stdout);
    let line = text
        .lines()
        .rev()
        .find(|line| !line.trim().is_empty())
        .unwrap_or("")
        .trim();
    if line.is_empty() {
        return Err(HostSearchFailure::external(
            "web.search: the host's search helper answered nothing; a search that was never \
             answered is not a search with no results",
        ));
    }
    let reply: Value = serde_json::from_str(line).map_err(|error| {
        HostSearchFailure::external(format!(
            "web.search: the host's search helper answered something that is not the protocol \
             JSON ({error}); no result can be read from it"
        ))
    })?;
    let Some(object) = reply.as_object() else {
        return Err(HostSearchFailure::external(
            "web.search: the host's search helper answered a JSON value that is not an object",
        ));
    };
    let outcome = object
        .get("outcome")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let reason = object
        .get("reason")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let engine_used = object
        .get("engineUsed")
        .and_then(Value::as_str)
        .map(str::to_string);
    let fallback_from = object
        .get("fallbackFrom")
        .and_then(Value::as_str)
        .map(str::to_string);
    let attempts = object.get("attempts").cloned().unwrap_or_else(|| json!([]));
    let host_elapsed = object
        .get("elapsedMs")
        .and_then(Value::as_u64)
        .unwrap_or(elapsed_ms);
    let results = object.get("results").and_then(Value::as_array);
    match outcome.as_str() {
        "results" | "empty" => {
            let mut hits = Vec::new();
            for item in results.map(Vec::as_slice).unwrap_or_default() {
                let url = item
                    .get("url")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if url.is_empty() {
                    // A result with no address cannot be cited or read; keeping it would put a
                    // line in the answer that web.fetch can never open.
                    continue;
                }
                hits.push(SearchHit {
                    title: item
                        .get("title")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string(),
                    url,
                    snippet: item
                        .get("snippet")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string(),
                    score: None,
                });
            }
            if outcome == "results" && hits.is_empty() {
                return Err(HostSearchFailure::external(
                    "web.search: the host answered `results` with no usable result in it; that is \
                     not an answer this tool can report",
                ));
            }
            Ok(HostSearchAnswer {
                outcome,
                engine: host.engine.clone(),
                engine_used,
                fallback_from,
                hits,
                attempts,
                elapsed_ms: host_elapsed,
                reason,
            })
        }
        "blocked" | "parse_error" | "network_error" => Ok(HostSearchAnswer {
            outcome,
            engine: host.engine.clone(),
            engine_used,
            fallback_from,
            hits: Vec::new(),
            attempts,
            elapsed_ms: host_elapsed,
            reason,
        }),
        other => Err(HostSearchFailure::external(format!(
            "web.search: the host's helper answered the outcome {other:?}, which this build does \
             not know. It knows results / empty / blocked / parse_error / network_error{}",
            if reason.is_empty() {
                String::new()
            } else {
                format!(" (its reason: {reason})")
            }
        ))),
    }
}

/// One request id per query: the helper echoes it, so a reply cannot be paired with the wrong
/// question if this ever grows to more than one request per call.
fn request_id(query: &str) -> String {
    let digest = pet_kernel::canonical::sha256_digest(query.as_bytes());
    format!("websearch-{}", &digest[..16.min(digest.len())])
}

fn spawn_reader(
    mut pipe: Box<dyn Read + Send>,
    limit: usize,
) -> std::thread::JoinHandle<(Vec<u8>, bool)> {
    std::thread::spawn(move || {
        let mut kept: Vec<u8> = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut whole = true;
        loop {
            match pipe.read(&mut chunk) {
                Ok(0) => break,
                Ok(read) => {
                    if kept.len() + read > limit {
                        let room = limit.saturating_sub(kept.len());
                        kept.extend_from_slice(&chunk[..room]);
                        whole = false;
                        // Keep draining so the child is never blocked on a full pipe; what does
                        // not fit is dropped and the answer says the reply was cut.
                        continue;
                    }
                    kept.extend_from_slice(&chunk[..read]);
                }
                Err(_) => break,
            }
        }
        (kept, whole)
    })
}

fn tail_text(bytes: &[u8], limit: usize) -> String {
    let text = String::from_utf8_lossy(bytes);
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let redacted = pet_kernel::redact::redact_secrets(trimmed, "");
    let chars: Vec<char> = redacted.chars().collect();
    if chars.len() <= limit {
        return chars.into_iter().collect();
    }
    chars[chars.len() - limit..].iter().collect()
}
