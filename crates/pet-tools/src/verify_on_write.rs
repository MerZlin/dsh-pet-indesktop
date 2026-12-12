//! Verify-on-Write: a file is parsed the moment it is written, and the answer says so.
//!
//! The guide is explicit about both halves (`4.2`): "文件 `Write` 后立即触发对应的
//! Lint/Syntax 检查并返回结果", and its own stated abuse is "验证耗时过长，阻塞主执行
//! 循环". A check that spawns a compiler on every keystroke-facing write is the abuse; a
//! check that quietly does nothing is worse, because "no complaint" and "not looked at"
//! then read the same to the model.
//!
//! So there are exactly three outcomes per file, and none of them is silence:
//!
//! * [`SyntaxVerdict::Clean`] — a parser in this build read the whole file and found
//!   nothing to complain about;
//! * [`SyntaxVerdict::Rejected`] — it read the file and found line-level problems;
//! * [`SyntaxVerdict::Unavailable`] — nothing in this build parses that format, and this
//!   says so with the reason instead of returning an empty complaint list.
//!
//! What is checked where:
//!
//! * **JSON / TOML** are parsed in process, with the parser the build already links. No
//!   subprocess, no deadline, no cost worth measuring;
//! * **Python** is handed to an interpreter (`ast.parse`) by the caller, because this
//!   build has no Python parser and adding one would be a compile unit for a check a
//!   three-line script answers. [`python_script`] is that script and
//!   [`parse_python_run`] turns its answer into a verdict — the process itself belongs
//!   where processes already live (`spawn_command`), not here;
//! * anything else states that nothing checked it.
//!
//! The check never changes the outcome of the write: the bytes are on disk by the time it
//! runs, and a syntax error in what was just written is a fact about the file, not a
//! reason to call the write a failure.

use std::path::Path;
use std::time::{Duration, Instant};

use serde_json::Value;

use pet_kernel::ports::ToolExecution;
use pet_kernel::CancelToken;

/// The checker this build would use for a path, by extension.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Checker {
    Json,
    Toml,
    Python,
}

impl Checker {
    /// How the report names this checker. Stable: it is read by the model and recorded in
    /// the tool's details.
    pub fn label(self) -> &'static str {
        match self {
            Checker::Json => "json",
            Checker::Toml => "toml",
            Checker::Python => "python-ast",
        }
    }
}

/// The checker for a path, when this build has one.
///
/// By extension only. Content sniffing would be a second opinion nobody asked for: a file
/// named `.json` that does not parse is exactly the mistake this check exists to catch,
/// and guessing that it was "really" something else would erase the finding.
pub fn checker_for(path: &Path) -> Option<Checker> {
    let extension = path
        .extension()
        .map(|value| value.to_string_lossy().to_ascii_lowercase())
        .unwrap_or_default();
    match extension.as_str() {
        "json" => Some(Checker::Json),
        "toml" => Some(Checker::Toml),
        "py" | "pyi" => Some(Checker::Python),
        _ => None,
    }
}

/// One line-level finding.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SyntaxIssue {
    /// 1-based. A parser that cannot say where a problem is reports 1 and says so in the
    /// message, rather than inventing a column.
    pub line: u32,
    pub column: Option<u32>,
    pub message: String,
}

/// What the check concluded.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SyntaxVerdict {
    Clean,
    Rejected(Vec<SyntaxIssue>),
    /// Nothing in this build reads that format. The reason travels: "no checker" without
    /// a reason reads as a malfunction instead of a boundary.
    Unavailable {
        reason: String,
    },
    /// The checker ran and did not finish in time. Distinct from `Unavailable` on
    /// purpose: one is "this build cannot", the other is "this build tried and could not
    /// wait longer".
    TimedOut {
        after_ms: u64,
    },
    /// The check ran but produced an answer this build cannot read. Never reported as
    /// clean: an unreadable complaint is not an absence of complaints.
    Unreadable {
        detail: String,
    },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SyntaxReport {
    pub checker: String,
    pub path: String,
    pub verdict: SyntaxVerdict,
}

impl SyntaxReport {
    fn new(checker: &Checker, path: &Path, verdict: SyntaxVerdict) -> SyntaxReport {
        SyntaxReport {
            checker: checker.label().to_string(),
            path: path.to_string_lossy().to_string(),
            verdict,
        }
    }

    /// The report as the tool's `details` carry it: every field stated, no field omitted
    /// when it is empty.
    pub fn to_json(&self) -> Value {
        let mut value = serde_json::json!({
            "checker": self.checker,
            "path": self.path,
        });
        let object = value.as_object_mut().expect("object");
        match &self.verdict {
            SyntaxVerdict::Clean => {
                object.insert("verdict".to_string(), Value::String("clean".to_string()));
            }
            SyntaxVerdict::Rejected(issues) => {
                object.insert("verdict".to_string(), Value::String("rejected".to_string()));
                object.insert(
                    "issues".to_string(),
                    Value::Array(
                        issues
                            .iter()
                            .map(|issue| {
                                serde_json::json!({
                                    "line": issue.line,
                                    "column": issue.column,
                                    "message": issue.message,
                                })
                            })
                            .collect(),
                    ),
                );
            }
            SyntaxVerdict::Unavailable { reason } => {
                object.insert(
                    "verdict".to_string(),
                    Value::String("unavailable".to_string()),
                );
                object.insert("reason".to_string(), Value::String(reason.clone()));
            }
            SyntaxVerdict::TimedOut { after_ms } => {
                object.insert(
                    "verdict".to_string(),
                    Value::String("timed_out".to_string()),
                );
                object.insert("afterMs".to_string(), Value::Number((*after_ms).into()));
            }
            SyntaxVerdict::Unreadable { detail } => {
                object.insert(
                    "verdict".to_string(),
                    Value::String("unreadable".to_string()),
                );
                object.insert("detail".to_string(), Value::String(detail.clone()));
            }
        }
        value
    }

    /// The lines the **model** reads, appended to the tool's own answer.
    ///
    /// A clean file gets no lines at all: a check that adds "no errors" to every write is
    /// noise the model pays for on every turn. Everything else gets one line per finding,
    /// because the finding is the reason the check exists.
    pub fn model_lines(&self) -> Option<String> {
        match &self.verdict {
            SyntaxVerdict::Clean => None,
            SyntaxVerdict::Rejected(issues) => {
                let mut text = format!(
                    "syntax ({}): {} problem(s) in what was just written",
                    self.checker,
                    issues.len()
                );
                for issue in issues.iter().take(MAX_REPORTED_ISSUES) {
                    text.push('\n');
                    text.push_str(&format!("  line {}", issue.line));
                    if let Some(column) = issue.column {
                        text.push_str(&format!(", column {column}"));
                    }
                    text.push_str(": ");
                    text.push_str(&issue.message);
                }
                if issues.len() > MAX_REPORTED_ISSUES {
                    text.push_str(&format!(
                        "\n  … and {} more; the file does not parse, so fix the first one and \
                         write it again",
                        issues.len() - MAX_REPORTED_ISSUES
                    ));
                }
                Some(text)
            }
            SyntaxVerdict::Unavailable { reason } => Some(format!(
                "syntax: not checked — {reason}. Nothing in this answer says the file is \
                 valid, and nothing says it is broken."
            )),
            SyntaxVerdict::TimedOut { after_ms } => Some(format!(
                "syntax ({}): the check did not finish within {after_ms} ms, so this file is \
                 unchecked. Nothing in this answer says it is valid.",
                self.checker
            )),
            SyntaxVerdict::Unreadable { detail } => Some(format!(
                "syntax ({}): the check ran but its answer could not be read ({detail}), so \
                 this file is unchecked.",
                self.checker
            )),
        }
    }
}

/// How many findings the model-facing lines carry before they are counted instead.
///
/// The whole list is in `details`; this bounds the answer. A file with four hundred
/// problems is one broken file, not four hundred things to read.
pub const MAX_REPORTED_ISSUES: usize = 8;

/// Parses a file this build can parse in process, or says why it cannot.
///
/// Returns `None` when the format has no in-process parser — the caller decides what to
/// do about that (`py` goes to an interpreter, everything else is `Unavailable`).
pub fn check_in_process(path: &Path, bytes: &[u8]) -> Option<SyntaxReport> {
    match checker_for(path)? {
        Checker::Json => Some(SyntaxReport::new(
            &Checker::Json,
            path,
            match parse_json(bytes) {
                Ok(()) => SyntaxVerdict::Clean,
                Err(issue) => SyntaxVerdict::Rejected(vec![issue]),
            },
        )),
        Checker::Toml => Some(SyntaxReport::new(
            &Checker::Toml,
            path,
            match parse_toml(bytes) {
                Ok(()) => SyntaxVerdict::Clean,
                Err(issue) => SyntaxVerdict::Rejected(vec![issue]),
            },
        )),
        Checker::Python => None,
    }
}

/// The report for a format this build cannot read, naming the boundary.
pub fn unavailable(path: &Path) -> SyntaxReport {
    let extension = path
        .extension()
        .map(|value| value.to_string_lossy().to_ascii_lowercase())
        .unwrap_or_default();
    let reason = if extension.is_empty() {
        "the path has no extension, so there is no format to check it against".to_string()
    } else {
        format!(
            "no parser for .{extension} in this build: the write is on disk and readable, but \
             nothing here judges whether it is well formed"
        )
    };
    SyntaxReport {
        checker: "none".to_string(),
        path: path.to_string_lossy().to_string(),
        verdict: SyntaxVerdict::Unavailable { reason },
    }
}

fn parse_json(bytes: &[u8]) -> Result<(), SyntaxIssue> {
    let text = match std::str::from_utf8(bytes) {
        Ok(text) => text,
        Err(error) => {
            return Err(SyntaxIssue {
                line: 1,
                column: None,
                message: format!("not UTF-8 at byte {}: {}", error.valid_up_to(), error),
            })
        }
    };
    match serde_json::from_str::<serde_json::Value>(text) {
        Ok(_) => Ok(()),
        Err(error) => Err(SyntaxIssue {
            line: error.line() as u32,
            column: Some(error.column() as u32),
            message: error.to_string(),
        }),
    }
}

fn parse_toml(bytes: &[u8]) -> Result<(), SyntaxIssue> {
    let text = match std::str::from_utf8(bytes) {
        Ok(text) => text,
        Err(error) => {
            return Err(SyntaxIssue {
                line: 1,
                column: None,
                message: format!("not UTF-8 at byte {}: {}", error.valid_up_to(), error),
            })
        }
    };
    match text.parse::<toml::Table>() {
        Ok(_) => Ok(()),
        Err(error) => {
            let span = error.span();
            let line = match span {
                Some(range) => {
                    let upto = text.get(..range.start).unwrap_or_default();
                    (upto.matches('\n').count() as u32) + 1
                }
                None => 1,
            };
            Err(SyntaxIssue {
                line,
                column: None,
                message: error.message().to_string(),
            })
        }
    }
}

/// The script that asks an interpreter to parse a file without importing it.
///
/// `ast.parse` and not `import`: importing runs the module, and a check must not execute
/// the code it is checking. `-I` isolates the interpreter from the user's site packages and
/// environment, so the answer is about the file and not about what happens to be installed.
/// One line of tab-separated output per problem, and nothing at all when the file parses.
pub fn python_script() -> &'static str {
    r#"import ast, sys
try:
    with open(sys.argv[1], "rb") as handle:
        ast.parse(handle.read(), filename=sys.argv[1])
except SyntaxError as error:
    print("%s\t%s\t%s" % (error.lineno or 1, error.offset or "", error.msg))
    sys.exit(1)
sys.exit(0)
"#
}

/// What the interpreter answered: the calling side owns the process, this owns the reading.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PythonRun {
    /// The interpreter could not be started at all: no block on PATH, or a policy that
    /// does not let this turn start one. Both are `Unavailable` and both say why.
    NotRun { reason: String },
    /// The interpreter ran.
    Ran {
        exit_code: Option<i64>,
        stdout: String,
        stderr: String,
        /// Named when the run was stopped rather than finished: `cancelled` or `timeout`.
        interrupted: Option<&'static str>,
        elapsed_ms: u64,
    },
}

/// Turns an interpreter's answer into a verdict.
pub fn parse_python_run(path: &Path, run: &PythonRun) -> SyntaxReport {
    match run {
        PythonRun::NotRun { reason } => SyntaxReport::new(
            &Checker::Python,
            path,
            SyntaxVerdict::Unavailable {
                reason: reason.clone(),
            },
        ),
        PythonRun::Ran {
            exit_code,
            stdout,
            stderr,
            interrupted,
            elapsed_ms,
        } => {
            if let Some(reason) = interrupted {
                return SyntaxReport::new(
                    &Checker::Python,
                    path,
                    if *reason == "timeout" {
                        SyntaxVerdict::TimedOut {
                            after_ms: *elapsed_ms,
                        }
                    } else {
                        // A cancelled check is not a rejected file: the turn stopped, and
                        // saying the file was broken would be a verdict the check never
                        // reached.
                        SyntaxVerdict::Unavailable {
                            reason: "the check was stopped before it answered, because the \
                                     turn was cancelled"
                                .to_string(),
                        }
                    },
                );
            }
            if *exit_code == Some(0) {
                return SyntaxReport::new(&Checker::Python, path, SyntaxVerdict::Clean);
            }
            let issues = python_issues(stdout);
            if !issues.is_empty() {
                return SyntaxReport::new(&Checker::Python, path, SyntaxVerdict::Rejected(issues));
            }
            // A non-zero exit with nothing parseable on stdout: the interpreter failed for
            // its own reasons (missing file, broken installation, an encoding it refuses).
            // That is not a clean file and not a syntax error either.
            SyntaxReport::new(
                &Checker::Python,
                path,
                SyntaxVerdict::Unreadable {
                    detail: format!(
                        "the interpreter exited {exit_code:?} without a parseable complaint: {}",
                        first_line(stderr).unwrap_or_else(|| "no stderr".to_string())
                    ),
                },
            )
        }
    }
}

fn python_issues(stdout: &str) -> Vec<SyntaxIssue> {
    stdout
        .lines()
        .filter(|line| !line.trim().is_empty())
        .filter_map(|line| {
            let mut parts = line.splitn(3, '\t');
            let line_number = parts.next()?.trim().parse::<u32>().ok()?;
            let column = parts.next().and_then(|value| {
                let value = value.trim();
                if value.is_empty() {
                    None
                } else {
                    value.parse::<u32>().ok()
                }
            });
            let message = parts.next().unwrap_or("").trim().to_string();
            Some(SyntaxIssue {
                line: line_number.max(1),
                column,
                message: if message.is_empty() {
                    "the file does not parse".to_string()
                } else {
                    message
                },
            })
        })
        .collect()
}

fn first_line(text: &str) -> Option<String> {
    text.lines()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .map(str::to_string)
}

/// What one quiet child wrote: no envelope, no redaction, no tool-reporting vocabulary.
struct QuietRun {
    exit_code: Option<i64>,
    stdout: String,
    stderr: String,
    interrupted: Option<&'static str>,
    elapsed_ms: u64,
    /// Named when the program could not be started at all.
    spawn_error: Option<String>,
}

/// Runs a program that is not a tool call, under the same two disciplines a tool call gets.
///
/// This is **not** a second `run_child`. `run_child` exists to report a *tool execution* —
/// it builds the paged envelope, redacts credentials, accounts for leftover descendants and
/// writes the sentences the answer carries. A checker's answer is three tab-separated
/// fields, and routing it through that reporting path would mean parsing the report back
/// out of the envelope it was packed into.
///
/// What must not be duplicated is the two rules, and both are shared here rather than
/// re-implemented: [`crate::spawn_command`] is the one environment rule (no inherited
/// `*_SECRET`, no console window), and [`crate::process_tree::ProcessTree`] is the one kill
/// discipline (a stop reaches everything the child started, not just the child).
fn run_quiet(
    program: &str,
    args: &[String],
    cwd: &str,
    timeout: Duration,
    cancel: &CancelToken,
) -> QuietRun {
    use std::io::Read;

    let (mut tree, _tree_unavailable) = crate::process_tree::ProcessTree::new();
    let started_at = Instant::now();
    let mut child = match crate::spawn_command(program, args, cwd).spawn() {
        Ok(child) => child,
        Err(error) => {
            return QuietRun {
                exit_code: None,
                stdout: String::new(),
                stderr: String::new(),
                interrupted: None,
                elapsed_ms: started_at.elapsed().as_millis() as u64,
                spawn_error: Some(error.to_string()),
            }
        }
    };
    let _ = tree.attach(&child);
    // Both pipes are drained by their own threads from here on, so a child that writes
    // more than one pipe buffer keeps running instead of deadlocking against this loop.
    let readers = (
        child.stdout.take().map(|mut pipe| {
            std::thread::spawn(move || {
                let mut kept = Vec::new();
                let mut buffer = [0u8; 4096];
                loop {
                    match pipe.read(&mut buffer) {
                        Ok(0) | Err(_) => break,
                        Ok(count) => {
                            // Kept bounded: a parser complaint is a few dozen bytes per
                            // finding, so anything past the cap is a checker that went
                            // wrong, and this cap is what keeps it from filling memory
                            // inside a write.
                            let room = QUIET_CAPTURE_LIMIT.saturating_sub(kept.len());
                            if room > 0 {
                                kept.extend_from_slice(&buffer[..count.min(room)]);
                            }
                        }
                    }
                }
                kept
            })
        }),
        child.stderr.take().map(|mut pipe| {
            std::thread::spawn(move || {
                let mut kept = Vec::new();
                let mut buffer = [0u8; 4096];
                loop {
                    match pipe.read(&mut buffer) {
                        Ok(0) | Err(_) => break,
                        Ok(count) => {
                            let room = QUIET_CAPTURE_LIMIT.saturating_sub(kept.len());
                            if room > 0 {
                                kept.extend_from_slice(&buffer[..count.min(room)]);
                            }
                        }
                    }
                }
                kept
            })
        }),
    );

    let mut interrupted: Option<&'static str> = None;
    let mut exit_status = None;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                exit_status = Some(status);
                break;
            }
            Ok(None) => {}
            Err(_) => break,
        }
        if cancel.is_cancelled() {
            interrupted = Some("cancelled");
            break;
        }
        if started_at.elapsed() >= timeout {
            interrupted = Some("timeout");
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    if interrupted.is_some() {
        let _ = tree.terminate();
        let _ = child.kill();
        let _ = child.wait();
    }
    let elapsed_ms = started_at.elapsed().as_millis() as u64;
    let stdout = readers
        .0
        .and_then(|handle| handle.join().ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
        .unwrap_or_default();
    let stderr = readers
        .1
        .and_then(|handle| handle.join().ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
        .unwrap_or_default();
    QuietRun {
        exit_code: exit_status.and_then(|status| status.code()).map(i64::from),
        stdout,
        stderr,
        interrupted,
        elapsed_ms,
        spawn_error: None,
    }
}

/// How much of a checker's two streams is kept. A parser complaint is a few dozen bytes per
/// finding; anything past this is a checker that went wrong, and the bound is what keeps a
/// broken one from filling memory inside a write.
const QUIET_CAPTURE_LIMIT: usize = 16 * 1024;

/// How long a Python parse may take before it is abandoned.
///
/// Generous next to a real parse (tens of milliseconds for a large module) and small next to
/// a turn, because the guide's own listed abuse for this feature is a check that blocks the
/// loop it was meant to shorten.
pub const PYTHON_CHECK_TIMEOUT: Duration = Duration::from_secs(3);

/// Checks a Python file with an interpreter, if one can be started.
///
/// Two interpreters are tried by name, because "python" is what Windows ships and "python3"
/// is what everything else calls it; a spawn failure on the first is not a verdict, so it
/// falls through to the second. `PET_PYTHON` overrides both, for a machine whose interpreter
/// lives somewhere the PATH does not name.
pub fn check_python(path: &Path, workspace: &Path, cancel: &CancelToken) -> PythonRun {
    let mut candidates: Vec<String> = Vec::new();
    if let Some(explicit) = std::env::var_os("PET_PYTHON") {
        candidates.push(explicit.to_string_lossy().to_string());
    }
    candidates.push("python".to_string());
    candidates.push("python3".to_string());
    let script = python_script();
    let argument = path.to_string_lossy().to_string();
    let cwd = workspace.to_string_lossy().to_string();
    let mut first_failure: Option<String> = None;
    for candidate in candidates {
        let args = vec![
            "-I".to_string(),
            "-c".to_string(),
            script.to_string(),
            argument.clone(),
        ];
        let run = run_quiet(&candidate, &args, &cwd, PYTHON_CHECK_TIMEOUT, cancel);
        if let Some(error) = run.spawn_error {
            if first_failure.is_none() {
                first_failure = Some(error);
            }
            continue;
        }
        return PythonRun::Ran {
            exit_code: run.exit_code,
            stdout: run.stdout,
            stderr: run.stderr,
            interrupted: run.interrupted,
            elapsed_ms: run.elapsed_ms,
        };
    }
    PythonRun::NotRun {
        reason: format!(
            "no Python interpreter could be started for this check ({}); the file was written \
             and is readable, but nothing here judged whether it parses",
            first_failure
                .unwrap_or_else(|| "no candidate interpreter exists on this machine".to_string())
        ),
    }
}

/// The check for one file that was just written: the single entry the write tools call.
///
/// Dispatch is by format. JSON and TOML are parsed from the bytes in hand; Python goes to
/// an interpreter that reads the file **from disk**, so what is judged is what was
/// published rather than a copy this process hopes matches it. Everything else states the
/// boundary instead of returning an empty complaint list.
pub fn check(path: &Path, bytes: &[u8], workspace: &Path, cancel: &CancelToken) -> SyntaxReport {
    match checker_for(path) {
        Some(Checker::Python) => {
            let run = check_python(path, workspace, cancel);
            parse_python_run(path, &run)
        }
        Some(_) => check_in_process(path, bytes).unwrap_or_else(|| unavailable(path)),
        None => unavailable(path),
    }
}

/// Records the check in the execution's `details`, and nothing else.
///
/// For a tool whose answer is already a JSON report: the report carries the verdict where a
/// reader expects it (`"syntax"`), so appending lines after the JSON would make the answer
/// unparseable. `fs.write`'s answer is a line of text and uses [`attach`] instead.
pub fn record(execution: &mut ToolExecution, report: &SyntaxReport) {
    let details = execution
        .details
        .get_or_insert_with(|| serde_json::json!({}));
    if let Some(object) = details.as_object_mut() {
        object.insert("syntaxCheck".to_string(), report.to_json());
    }
}

/// Adds the check to a finished tool execution: the model-facing lines onto the output,
/// the structured report into `details`.
///
/// The output is **appended to**, never replaced: `fs.write`'s answer is the digest line
/// the caller reads (`D4.5-A4`), and a check is an addition to that answer rather than a
/// new answer. A clean file adds nothing at all, so the common case costs no bytes.
///
/// The output digest is recomputed from the bytes this leaves behind. `ToolExecution::
/// succeeded` derives it from the output it was handed, and the turn loop compares that
/// field against the blob it actually stored — a digest left describing the *shorter*
/// answer would be recorded as "the tool's own digest disagrees with the bytes", which is
/// exactly the kind of fact this harness must not manufacture.
pub fn attach(execution: &mut ToolExecution, report: &SyntaxReport) {
    if let Some(lines) = report.model_lines() {
        if let Some(output) = &mut execution.output {
            let mut text = String::from_utf8_lossy(output).to_string();
            if !text.ends_with('\n') {
                text.push('\n');
            }
            text.push_str(&lines);
            let bytes = text.into_bytes();
            execution.output_digest = Some(pet_kernel::canonical::sha256_digest(bytes.as_slice()));
            *output = bytes;
        } else {
            execution.summary.push_str("; ");
            execution.summary.push_str(&lines);
        }
    }
    record(execution, report);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_json_file_with_a_trailing_comma_is_rejected_at_the_line_it_is_on() {
        let path = Path::new("notes.json");
        let report = check_in_process(path, b"{\n  \"a\": 1,\n  \"b\": 2,\n}\n").expect("json");
        assert_eq!(report.checker, "json");
        match &report.verdict {
            SyntaxVerdict::Rejected(issues) => {
                assert_eq!(issues.len(), 1);
                // Line 4, not 3: the parser reports where the unexpected token **is**, and
                // the comma's owner is the `}` it precedes. Repeating the parser's own line
                // is the honest thing here — a check that corrected it to "the line the
                // comma is on" would be a second opinion about the same file.
                assert_eq!(
                    issues[0].line, 4,
                    "the `}}` that follows the comma: {issues:?}"
                );
                assert!(issues[0].column.is_some());
            }
            other => panic!("a trailing comma is not valid JSON: {other:?}"),
        }
        let lines = report
            .model_lines()
            .expect("a rejection is the model's business");
        assert!(lines.contains("line 4"), "{lines}");
    }

    #[test]
    fn a_json_file_that_parses_adds_nothing_to_the_answer() {
        let report = check_in_process(Path::new("a.json"), b"{\"a\": [1, 2]}").expect("json");
        assert_eq!(report.verdict, SyntaxVerdict::Clean);
        assert_eq!(
            report.model_lines(),
            None,
            "a clean file must not cost the model a line on every write"
        );
    }

    #[test]
    fn a_toml_file_with_a_broken_table_is_rejected_at_the_line_it_is_on() {
        let report =
            check_in_process(Path::new("config.toml"), b"a = 1\n[t]\nb = \n").expect("toml");
        match &report.verdict {
            SyntaxVerdict::Rejected(issues) => assert_eq!(issues[0].line, 3, "{issues:?}"),
            other => panic!("a key with no value is not valid TOML: {other:?}"),
        }
    }

    #[test]
    fn a_format_this_build_cannot_read_says_so_and_names_the_extension() {
        let report = unavailable(Path::new("src/main.rs"));
        match &report.verdict {
            SyntaxVerdict::Unavailable { reason } => {
                assert!(reason.contains(".rs"), "{reason}");
            }
            other => panic!("a language with no parser here is unavailable: {other:?}"),
        }
        let lines = report
            .model_lines()
            .expect("the model has to know it was not checked");
        assert!(lines.contains("not checked"), "{lines}");
        assert!(
            lines.contains("nothing says it is broken"),
            "the boundary is two-sided: {lines}"
        );
    }

    #[test]
    fn the_python_interpreter_script_reports_one_tab_separated_line_per_problem() {
        let script = python_script();
        assert!(
            script.contains("ast.parse"),
            "the check must parse, not import: {script}"
        );
        assert!(
            !script.contains("importlib"),
            "importing the module would run the code under check: {script}"
        );
    }

    #[test]
    fn a_python_complaint_becomes_a_line_level_issue() {
        let report = parse_python_run(
            Path::new("m.py"),
            &PythonRun::Ran {
                exit_code: Some(1),
                stdout: "7\t13\tinvalid syntax\n".to_string(),
                stderr: String::new(),
                interrupted: None,
                elapsed_ms: 120,
            },
        );
        match &report.verdict {
            SyntaxVerdict::Rejected(issues) => {
                assert_eq!(issues[0].line, 7);
                assert_eq!(issues[0].column, Some(13));
                assert_eq!(issues[0].message, "invalid syntax");
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn an_interpreter_that_fails_without_a_complaint_is_unreadable_not_clean() {
        let report = parse_python_run(
            Path::new("m.py"),
            &PythonRun::Ran {
                exit_code: Some(2),
                stdout: String::new(),
                stderr: "python: can't open file 'm.py': [Errno 2] No such file".to_string(),
                interrupted: None,
                elapsed_ms: 40,
            },
        );
        match &report.verdict {
            SyntaxVerdict::Unreadable { detail } => {
                assert!(detail.contains("No such file"), "{detail}")
            }
            other => panic!("a failed run is not a clean file: {other:?}"),
        }
    }

    #[test]
    fn a_check_stopped_by_the_cancel_is_not_a_verdict_on_the_file() {
        let report = parse_python_run(
            Path::new("m.py"),
            &PythonRun::Ran {
                exit_code: None,
                stdout: String::new(),
                stderr: String::new(),
                interrupted: Some("cancelled"),
                elapsed_ms: 30,
            },
        );
        match &report.verdict {
            SyntaxVerdict::Unavailable { reason } => assert!(reason.contains("cancelled")),
            other => panic!("a cancelled check reached no verdict: {other:?}"),
        }
    }

    #[test]
    fn a_check_that_ran_past_its_deadline_is_timed_out_and_says_for_how_long() {
        let report = parse_python_run(
            Path::new("m.py"),
            &PythonRun::Ran {
                exit_code: None,
                stdout: String::new(),
                stderr: String::new(),
                interrupted: Some("timeout"),
                elapsed_ms: 3_000,
            },
        );
        assert_eq!(report.verdict, SyntaxVerdict::TimedOut { after_ms: 3_000 });
        assert!(report
            .model_lines()
            .expect("the model has to know")
            .contains("3000 ms"));
    }

    #[test]
    fn the_structured_report_states_the_verdict_even_when_there_is_nothing_to_report() {
        let report = check_in_process(Path::new("a.json"), b"{}").expect("json");
        let json = report.to_json();
        assert_eq!(json["verdict"], serde_json::json!("clean"));
        assert_eq!(json["checker"], serde_json::json!("json"));
        assert_eq!(json["path"], serde_json::json!("a.json"));
    }
}
