//! The environment line (P2-3, `docs/design/FEIYU-T0-AGENT-DESIGN.md` §2.6.3): where this
//! process is running, stated on **every** request.
//!
//! **What was missing.** A prompt told the model where the *workspace root* is — the path tool
//! arguments resolve against, one line of the capability snapshot — and nothing else: not the
//! branch, not whether the tree was dirty, not which commit the work stands on. So a model told
//! "fix the bug" could not tell a clean `main` from a dirty feature branch, and every claim it
//! made about "the repository" was made blind.
//!
//! **Where it goes, and why there.** Into the request's own tail: appended to the messages after
//! everything the context assembler produced, never into the system message. The system message
//! is the cached prefix — the same bytes in the same order on every request of every turn, which
//! is the only reason a cache hit is possible — and a branch name cannot live there without
//! paying a full prefix miss every time somebody commits. Here it costs the suffix of one
//! request, is recomputed for the next one, and sits in the same place every time (see
//! `TurnSession::request_messages`, which appends it last, exactly where the image placeholder
//! and a replayed refusal already go).
//!
//! **Honest, or nothing.** Three failures are three different facts and each is stated in its own
//! words: no runnable `git`, a directory that is not a repository, and a `git` that ran and
//! failed. None of them may be rendered as an empty field — a model that reads `staged=` with
//! nothing after it has to be able to tell "nothing is staged" from "nobody looked", and a
//! missing branch name must never turn into a guessed one.
//!
//! **Bounded.** Both commands share one [`PROBE_TIMEOUT_MS`] deadline; the captured text and the
//! rendered line are capped; a git that floods its pipes is killed the way a hanging verification
//! is, by the verifier's own runner ([`crate::verify::run_text`]). When a count is only a lower
//! bound the line says so, because a truncated `git status` presented as complete is a clean tree
//! that is not clean.

use std::path::Path;
use std::time::{Duration, Instant};

use crate::verify::{run_text, BoundedText};

/// The ceiling on the whole probe: both commands together, not each.
///
/// It is short on purpose. This runs on every request of every turn, and a model call is waiting
/// behind it; a probe that needs longer than this is a fact worth stating ("it did not finish")
/// rather than something worth making the person wait for.
pub const PROBE_TIMEOUT_MS: u64 = 1_500;

/// The `git status` questions, asked as one command.
///
/// `--porcelain=v1` is the machine form (two status columns, one entry per line) and `--branch`
/// puts the branch on the first line, so the branch and the dirty files cost one process instead
/// of two. `--untracked-files=normal` is stated rather than inherited: a repository configured
/// with `status.showUntrackedFiles=no` would otherwise silently drop its untracked files, and
/// "no untracked files" is a claim about the tree, not about the reader's configuration.
///
/// `--no-optional-locks` is what keeps this a *read*: without it git refreshes and rewrites the
/// index it just stat'ed, so a status the model asked for would change the working copy it was
/// asked about. It needs git ≥ 2.20 (2018); an older git refuses the option, and the line then
/// says `git status failed with exit code 129` instead of quietly taking the lock.
pub const STATUS_ARGS: &[&str] = &[
    "--no-optional-locks",
    "status",
    "--porcelain=v1",
    "--branch",
    "--untracked-files=normal",
];

/// The last commit, as one line: the short hash and the subject.
pub const LOG_ARGS: &[&str] = &["--no-optional-locks", "log", "-1", "--format=%h %s"];

/// How much of `git status` is kept. Past it the counts are lower bounds, and the line says so.
const STATUS_OUTPUT_CAP_BYTES: usize = 256 * 1024;

/// The working directory as it is printed: the tail is kept, because the tail is the part that
/// says *where in there*.
const CWD_MAX_CHARS: usize = 120;

/// A branch name as it is printed. Longer than any branch anybody reads; bounded all the same.
const BRANCH_MAX_CHARS: usize = 80;

/// The commit subject as it is printed. The short hash is never cut: it is the address.
const SUBJECT_MAX_CHARS: usize = 80;

/// How much of git's own complaint is quoted back.
const REASON_MAX_CHARS: usize = 120;

/// A backstop on the whole line. No field bound above can reach it; a value that grew past it is
/// cut and marked rather than sent unbounded.
const LINE_MAX_CHARS: usize = 400;

/// The word that marks the block on the wire. One line, one fixed field order.
const MARKER: &str = "[environment]";

/// What a probe found: the directory it ran in and what git said about it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EnvironmentFacts {
    /// The working directory, as the turn's snapshot names it, bounded for the wire.
    pub cwd: String,
    pub git: GitState,
}

/// Everything git was asked, and had an answer to.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GitState {
    /// A working tree, with what `git status` and `git log` said about it.
    WorkTree(WorkTree),
    /// Nothing was learned, and this is the honest reason, in one bounded sentence.
    Unknown(String),
}

/// One working tree's state.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WorkTree {
    pub branch: Branch,
    pub head: Head,
    /// Entries with a non-blank index column: a change that is already staged.
    pub staged: u64,
    /// Entries with a non-blank worktree column: a tracked change that is not staged. Untracked
    /// entries are counted in [`WorkTree::untracked`] instead — they are not "not staged", they
    /// are not in the repository's view at all.
    pub unstaged: u64,
    pub untracked: u64,
    /// `true` when `git status` was cut off, so all three counts are lower bounds.
    pub counts_are_lower_bounds: bool,
}

/// Which branch the tree is on, as git reported it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Branch {
    Named(String),
    /// `HEAD` is not on a branch (a detached checkout). Stated as what it is: naming a commit as
    /// if it were a branch would be an invented answer.
    Detached,
}

/// What the last commit is.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Head {
    Commit {
        hash: String,
        subject: String,
    },
    /// The branch has no commits yet — git said so in the status header, so this is read, not
    /// guessed from an empty `git log`.
    NoneYet,
    /// `git log` answered with nothing usable, and this is what it said.
    Unreadable(String),
}

impl EnvironmentFacts {
    /// The line this request carries, in its fixed field order.
    pub fn render(&self) -> String {
        let cwd = &self.cwd;
        let line = match &self.git {
            GitState::WorkTree(tree) => {
                let lower = if tree.counts_are_lower_bounds {
                    "+"
                } else {
                    ""
                };
                let note = if tree.counts_are_lower_bounds {
                    format!(
                        " · note=git status was cut off at {STATUS_OUTPUT_CAP_BYTES} bytes, so \
                         the three counts are lower bounds"
                    )
                } else {
                    String::new()
                };
                format!(
                    "{MARKER} cwd={cwd} · branch={} · last commit={} · staged={}{lower} · \
                     unstaged={}{lower} · untracked={}{lower}{note}",
                    render_branch(&tree.branch),
                    render_head(&tree.head),
                    tree.staged,
                    tree.unstaged,
                    tree.untracked,
                )
            }
            GitState::Unknown(why) => format!(
                "{MARKER} cwd={cwd} · branch=unavailable · last commit=unavailable · \
                 staged=unavailable · unstaged=unavailable · untracked=unavailable · reason={why}"
            ),
        };
        bound_line(line)
    }
}

/// Probes `workspace_root` and returns the line this request states.
///
/// Never fails and never returns an empty string: every path through it ends in either the facts
/// or the reason there are none.
pub fn line(workspace_root: &str) -> String {
    probe_with("git", STATUS_ARGS, workspace_root).render()
}

/// The line for a probe that never came back at all.
///
/// Reachable only if the blocking task panicked; it states that instead of leaving the request
/// with no block, because a missing block and a clean tree look the same to a reader.
pub fn unprobed(workspace_root: &str) -> String {
    EnvironmentFacts {
        cwd: bound_cwd(workspace_root),
        git: GitState::Unknown("the environment probe did not finish".to_string()),
    }
    .render()
}

/// The probe itself, with the program and the status arguments named by the caller so a test can
/// ask what a missing git or a failing one looks like without touching the process environment.
fn probe_with(program: &str, status_args: &[&str], workspace_root: &str) -> EnvironmentFacts {
    probe_capped(
        program,
        status_args,
        workspace_root,
        STATUS_OUTPUT_CAP_BYTES,
    )
}

/// The probe, with the capture ceiling stated by the caller.
///
/// The ceiling is a parameter rather than a constant read here because it is the *only* way to
/// exercise the truncation path: a status past 256 KiB needs thousands of files, and a test that
/// silently skipped the case would leave "a cut count is reported as a lower bound" as a claim.
fn probe_capped(
    program: &str,
    status_args: &[&str],
    workspace_root: &str,
    cap_bytes: usize,
) -> EnvironmentFacts {
    let deadline = Instant::now() + Duration::from_millis(PROBE_TIMEOUT_MS);
    let named = workspace_root.trim();
    let cwd = bound_cwd(named);
    let unknown = |why: String| EnvironmentFacts {
        cwd: cwd.clone(),
        git: GitState::Unknown(why),
    };
    if named.is_empty() {
        return unknown("the harness named no working directory".to_string());
    }
    let root = Path::new(named);
    if !root.is_dir() {
        return unknown(format!("{named} is not a readable directory"));
    }
    let status = match run_text(program, status_args, root, remaining_ms(deadline)) {
        Ok(status) => status,
        Err(error) => {
            return unknown(format!(
                "no runnable git ({})",
                quote(&error, REASON_MAX_CHARS)
            ))
        }
    };
    if status.timed_out {
        return unknown(format!(
            "git status did not finish within {PROBE_TIMEOUT_MS} ms"
        ));
    }
    if status.exit_code != Some(0) {
        return unknown(failure_reason("git status", &status));
    }
    let kept = kept_bytes(&status, cap_bytes);
    let counts_are_lower_bounds = kept < status.stdout.len() || !status.complete;
    let text = &status.stdout[..kept];
    // A cap that lands inside the header leaves a fragment of a branch name, and a fragment is
    // exactly the invented answer this block must never give. The counts may be lower bounds;
    // a name may not be half a name.
    if counts_are_lower_bounds && !text.contains('\n') {
        return unknown(
            "git status was cut off before its first line ended, so the branch is unknown"
                .to_string(),
        );
    }
    let reading = match read_status(text) {
        Some(reading) => reading,
        None => {
            return unknown(
                "git status printed no branch header, so the repository state is unknown"
                    .to_string(),
            )
        }
    };
    let branch = match reading.branch {
        HeaderBranch::Named(name) => Branch::Named(name),
        HeaderBranch::Detached => Branch::Detached,
    };
    // The commit is a second question, asked only of a repository that answered the first one. A
    // branch with no commits yet is answered by the header itself; asking `git log` there would
    // only produce a failure to explain away.
    let head = if reading.no_commits {
        Head::NoneYet
    } else {
        read_head(program, root, deadline)
    };
    EnvironmentFacts {
        cwd,
        git: GitState::WorkTree(WorkTree {
            branch,
            head,
            staged: reading.staged,
            unstaged: reading.unstaged,
            untracked: reading.untracked,
            counts_are_lower_bounds,
        }),
    }
}

/// `git log -1`'s answer, bounded by what is left of the probe's shared deadline.
fn read_head(program: &str, root: &Path, deadline: Instant) -> Head {
    let log = match run_text(program, LOG_ARGS, root, remaining_ms(deadline)) {
        Ok(log) => log,
        Err(error) => {
            return Head::Unreadable(format!(
                "no runnable git ({})",
                quote(&error, REASON_MAX_CHARS)
            ))
        }
    };
    if log.timed_out {
        return Head::Unreadable("git log did not finish inside the probe's deadline".to_string());
    }
    if log.exit_code != Some(0) {
        return Head::Unreadable(failure_reason("git log", &log));
    }
    let line = log.stdout.lines().next().unwrap_or("").trim();
    if line.is_empty() {
        return Head::Unreadable("git log printed an empty last commit".to_string());
    }
    // `%h %s`: the short hash, then the subject. A subject may be cut; the hash is the address
    // and is kept whole.
    let mut parts = line.splitn(2, ' ');
    let hash = parts.next().unwrap_or("").to_string();
    let subject = parts.next().unwrap_or("").trim();
    let total = subject.chars().count();
    let (subject, cut) = cut_right(subject, SUBJECT_MAX_CHARS);
    let subject = if cut {
        format!(
            "{subject}…(+{} chars)",
            total.saturating_sub(SUBJECT_MAX_CHARS)
        )
    } else {
        subject
    };
    Head::Commit { hash, subject }
}

/// The bytes of `git status` this probe parses, on a character boundary.
fn kept_bytes(status: &BoundedText, cap_bytes: usize) -> usize {
    let mut kept = status.stdout.len().min(cap_bytes);
    while kept > 0 && !status.stdout.is_char_boundary(kept) {
        kept -= 1;
    }
    kept
}

/// What `git status --porcelain=v1 --branch` said, before the two halves are put together.
struct StatusReading {
    branch: HeaderBranch,
    no_commits: bool,
    staged: u64,
    unstaged: u64,
    untracked: u64,
}

enum HeaderBranch {
    Named(String),
    Detached,
}

/// Reads the porcelain output: the branch header, then one `XY path` line per entry.
///
/// `None` when the branch header is missing — a `--branch` run always prints one, so its absence
/// means the output is not the shape this code knows, and the honest answer is "unknown" rather
/// than a guess read out of whatever lines are there.
fn read_status(text: &str) -> Option<StatusReading> {
    let mut lines = text.lines();
    let header = lines.next()?.strip_prefix("## ")?;
    let (branch, no_commits) = match header.strip_prefix("No commits yet on ") {
        Some(name) => (HeaderBranch::Named(name.trim().to_string()), true),
        None => (read_header_branch(header), false),
    };
    let mut reading = StatusReading {
        branch,
        no_commits,
        staged: 0,
        unstaged: 0,
        untracked: 0,
    };
    for line in lines {
        reading.count(line);
    }
    Some(reading)
}

impl StatusReading {
    fn count(&mut self, line: &str) {
        let bytes = line.as_bytes();
        // A porcelain v1 entry is exactly two status columns and then a path. Anything shorter
        // is not an entry (a blank line at the end of the output, for one).
        if bytes.len() < 3 {
            return;
        }
        let index = bytes[0] as char;
        let worktree = bytes[1] as char;
        match (index, worktree) {
            // `??` is untracked: in neither column, and not a staged change either.
            ('?', '?') => self.untracked += 1,
            // `!!` is an ignored entry, which only appears with `--ignored`. Not asked for, and
            // not a dirty file if it did.
            ('!', '!') => {}
            _ => {
                if index != ' ' {
                    self.staged += 1;
                }
                if worktree != ' ' {
                    self.unstaged += 1;
                }
            }
        }
    }
}

/// The branch half of a porcelain header: `main`, `main...origin/main [ahead 1]`, or a detached
/// `HEAD (no branch)`.
fn read_header_branch(header: &str) -> HeaderBranch {
    let mut rest = header;
    if let Some(index) = rest.find("...") {
        rest = &rest[..index];
    }
    if let Some(index) = rest.find(" [") {
        rest = &rest[..index];
    }
    let name = rest.trim();
    if name == "HEAD (no branch)" || name.starts_with("HEAD (") {
        return HeaderBranch::Detached;
    }
    HeaderBranch::Named(name.to_string())
}

/// Git's own words for a failed command, bounded: the first line of stderr when there is one,
/// the exit code always. "Not a git repository" is git's sentence, not one this code invents.
fn failure_reason(what: &str, run: &BoundedText) -> String {
    let code = match run.exit_code {
        Some(code) => code.to_string(),
        None => "unknown".to_string(),
    };
    let spoken = run.stderr.lines().next().unwrap_or("").trim();
    if spoken.is_empty() {
        return format!("{what} failed with exit code {code}");
    }
    format!(
        "{what} failed with exit code {code}: {}",
        quote(spoken, REASON_MAX_CHARS)
    )
}

fn render_branch(branch: &Branch) -> String {
    match branch {
        Branch::Named(name) => cut_right(name, BRANCH_MAX_CHARS).0,
        Branch::Detached => "HEAD detached (not on a branch)".to_string(),
    }
}

fn render_head(head: &Head) -> String {
    match head {
        Head::Commit { hash, subject } if subject.is_empty() => hash.clone(),
        Head::Commit { hash, subject } => format!("{hash} {subject}"),
        Head::NoneYet => "none (the branch has no commits yet)".to_string(),
        Head::Unreadable(why) => format!("unavailable ({why})"),
    }
}

/// The working directory as it is printed. Whitelists nothing — a path is data — and bounds it
/// from the left, because the tail is the part that says where in there.
fn bound_cwd(cwd: &str) -> String {
    let trimmed = cwd.trim();
    if trimmed.is_empty() {
        return "unavailable (the harness named no working directory)".to_string();
    }
    let (kept, cut) = cut_left(trimmed, CWD_MAX_CHARS);
    if cut {
        format!("…{kept}")
    } else {
        kept
    }
}

/// The line is bounded as a whole, last: a value that grew past the ceiling is cut and marked
/// rather than sent unbounded.
fn bound_line(line: String) -> String {
    let (kept, cut) = cut_right(&line, LINE_MAX_CHARS);
    if cut {
        format!("{kept}…")
    } else {
        kept
    }
}

/// One line, for a quotation of git's own words: line endings out, runs of blanks collapsed, and
/// a character ceiling so a complaint cannot become a prompt.
fn quote(text: &str, max_chars: usize) -> String {
    let flattened = text.split_whitespace().collect::<Vec<_>>().join(" ");
    cut_right(&flattened, max_chars).0
}

/// Cuts to `max_chars` keeping the head.
fn cut_right(text: &str, max_chars: usize) -> (String, bool) {
    if text.chars().count() <= max_chars {
        return (text.to_string(), false);
    }
    (text.chars().take(max_chars).collect(), true)
}

/// Cuts to `max_chars` keeping the tail.
fn cut_left(text: &str, max_chars: usize) -> (String, bool) {
    let count = text.chars().count();
    if count <= max_chars {
        return (text.to_string(), false);
    }
    (text.chars().skip(count - max_chars).collect(), true)
}

/// What is left of the probe's shared budget, never zero (a zero would mean "no time", and the
/// runner turns that into "no attempt").
fn remaining_ms(deadline: Instant) -> u64 {
    let left = deadline.saturating_duration_since(Instant::now());
    (left.as_millis() as u64).max(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    // -----------------------------------------------------------------------------------------
    // Fixtures: a real repository, a real directory that is not one, and a real failing git.
    // -----------------------------------------------------------------------------------------

    struct Repo {
        root: std::path::PathBuf,
    }

    impl Repo {
        fn git(&self, args: &[&str]) -> String {
            let output = std::process::Command::new("git")
                .args(args)
                .current_dir(&self.root)
                .output()
                .unwrap_or_else(|error| panic!("git {args:?} could not run: {error}"));
            assert!(
                output.status.success(),
                "git {args:?} failed: {}",
                String::from_utf8_lossy(&output.stderr)
            );
            String::from_utf8_lossy(&output.stdout).into_owned()
        }

        fn write(&self, name: &str, body: &str) {
            std::fs::write(self.root.join(name), body).expect("fixture file");
        }
    }

    fn scratch(label: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-env-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("scratch directory");
        root
    }

    /// A repository on a branch this test names itself, with one commit, so the assertions can
    /// state the expected branch and subject without asking git what they are.
    ///
    /// The branch is set by name because `git init` takes its initial branch from the machine's
    /// own gitconfig: a test that asserted whatever `init` picked would be testing the machine.
    fn repository(label: &str) -> Repo {
        let root = scratch(label).join("work");
        std::fs::create_dir_all(&root).expect("work directory");
        let repo = Repo { root };
        repo.git(&["init", "--quiet"]);
        repo.git(&["symbolic-ref", "HEAD", "refs/heads/probe-branch"]);
        repo.git(&["config", "user.email", "probe@example.test"]);
        repo.git(&["config", "user.name", "Probe"]);
        repo.write("tracked.txt", "one\ntwo\nthree\n");
        repo.write("staged.txt", "before\n");
        repo.git(&["add", "."]);
        repo.git(&["commit", "--quiet", "-m", "the commit this probe must find"]);
        repo
    }

    fn probe_for_test(workspace_root: &str) -> EnvironmentFacts {
        probe_with("git", STATUS_ARGS, workspace_root)
    }

    fn cleanup(repo: &Repo) {
        if let Some(parent) = repo.root.parent() {
            let _ = std::fs::remove_dir_all(parent);
        }
    }

    /// One field of the rendered line, read back off its bytes.
    fn field<'a>(line: &'a str, name: &str) -> &'a str {
        let marker = format!("{name}=");
        let start = line
            .find(&marker)
            .unwrap_or_else(|| panic!("{name} is not on the line: {line}"))
            + marker.len();
        let rest = &line[start..];
        let end = rest.find(" · ").unwrap_or(rest.len());
        &rest[..end]
    }

    // -----------------------------------------------------------------------------------------
    // ⑤ (a): a real repository is read as itself
    // -----------------------------------------------------------------------------------------

    #[test]
    fn a_real_repository_reports_its_own_branch_and_its_own_dirty_files() {
        let repo = repository("dirty");
        // One staged file (modified and added), one unstaged (modified, not added), one
        // untracked. Three different columns, three different buckets.
        repo.write("staged.txt", "after\n");
        repo.git(&["add", "staged.txt"]);
        repo.write("tracked.txt", "one\nchanged\nthree\n");
        repo.write("untracked.txt", "new\n");

        let facts = probe_for_test(&repo.root.to_string_lossy());
        let line = facts.render();
        match &facts.git {
            GitState::WorkTree(tree) => {
                assert_eq!(
                    tree.branch,
                    Branch::Named("probe-branch".to_string()),
                    "the branch is git's answer, not a default: {line}"
                );
                assert_eq!(tree.staged, 1, "one path is staged: {line}");
                assert_eq!(tree.unstaged, 1, "one tracked path is dirty: {line}");
                assert_eq!(tree.untracked, 1, "one path is untracked: {line}");
                assert!(!tree.counts_are_lower_bounds, "nothing was cut: {line}");
                match &tree.head {
                    Head::Commit { hash, subject } => {
                        assert_eq!(
                            subject, "the commit this probe must find",
                            "the last commit is the one this test made: {line}"
                        );
                        assert!(
                            !hash.is_empty() && hash.chars().all(|c| c.is_ascii_hexdigit()),
                            "the short hash is a hex address: {line}"
                        );
                    }
                    other => panic!("the last commit is a commit: {other:?} in {line}"),
                }
            }
            other => panic!("a repository is a working tree: {other:?} in {line}"),
        }
        assert_eq!(field(&line, "cwd"), repo.root.to_string_lossy(), "{line}");
        assert_eq!(field(&line, "branch"), "probe-branch", "{line}");
        assert_eq!(field(&line, "staged"), "1", "{line}");
        assert_eq!(field(&line, "unstaged"), "1", "{line}");
        assert_eq!(field(&line, "untracked"), "1", "{line}");
        assert!(
            field(&line, "last commit").contains("the commit this probe must find"),
            "{line}"
        );
        cleanup(&repo);
    }

    #[test]
    fn a_tracked_file_that_is_merely_touched_is_not_reported_as_staged() {
        let repo = repository("touched");
        repo.write("tracked.txt", "one\ntwo\nthree\nfour\n");
        let facts = probe_for_test(&repo.root.to_string_lossy());
        let line = facts.render();
        match &facts.git {
            GitState::WorkTree(tree) => {
                assert_eq!(tree.staged, 0, "nothing was added: {line}");
                assert_eq!(
                    tree.unstaged, 1,
                    "the change is in the worktree column: {line}"
                );
                assert_eq!(tree.untracked, 0, "{line}");
            }
            other => panic!("{other:?}"),
        }
        cleanup(&repo);
    }

    #[test]
    fn a_detached_head_is_not_given_a_branch_name() {
        let repo = repository("detached");
        let hash = repo.git(&["rev-parse", "HEAD"]);
        repo.git(&["checkout", "--quiet", "--detach", hash.trim()]);
        let facts = probe_for_test(&repo.root.to_string_lossy());
        let line = facts.render();
        match &facts.git {
            GitState::WorkTree(tree) => {
                assert_eq!(tree.branch, Branch::Detached, "{line}");
                assert!(
                    matches!(&tree.head, Head::Commit { hash, .. } if !hash.is_empty()),
                    "the commit is still readable: {line}"
                );
            }
            other => panic!("still a working tree: {other:?}"),
        }
        assert!(line.contains("branch=HEAD detached"), "{line}");
        assert!(!line.contains("branch=HEAD ·"), "no invented name: {line}");
        cleanup(&repo);
    }

    #[test]
    fn a_branch_with_no_commits_says_so_instead_of_showing_an_empty_commit() {
        let root = scratch("unborn").join("work");
        std::fs::create_dir_all(&root).expect("work directory");
        let repo = Repo { root };
        repo.git(&["init", "--quiet"]);
        repo.git(&["symbolic-ref", "HEAD", "refs/heads/fresh-branch"]);
        let facts = probe_for_test(&repo.root.to_string_lossy());
        let line = facts.render();
        match &facts.git {
            GitState::WorkTree(tree) => {
                assert_eq!(
                    tree.branch,
                    Branch::Named("fresh-branch".to_string()),
                    "{line}"
                );
                assert_eq!(tree.head, Head::NoneYet, "{line}");
            }
            other => panic!("an empty repository is still a working tree: {other:?}"),
        }
        assert!(
            line.contains("no commits yet"),
            "an unborn branch states it: {line}"
        );
        assert!(!line.contains("last commit= ·"), "{line}");
        cleanup(&repo);
    }

    // -----------------------------------------------------------------------------------------
    // ⑤ (b): the three failures, each in its own words
    // -----------------------------------------------------------------------------------------

    #[test]
    fn a_directory_that_is_not_a_repository_says_so_instead_of_naming_a_branch() {
        // The path itself contains a branch name: a substring check over the whole line
        // read the probe's own cwd as "the probe named the main branch".
        let root = scratch("main-consolidated");
        let facts = probe_for_test(&root.to_string_lossy());
        let line = facts.render();
        match &facts.git {
            GitState::Unknown(why) => assert!(
                why.contains("not a git repository"),
                "git's own sentence is the reason: {why}"
            ),
            other => panic!("a plain directory has no branch: {other:?}"),
        }
        for name in ["branch", "last commit", "staged", "unstaged", "untracked"] {
            assert_eq!(
                field(&line, name),
                "unavailable",
                "{name} must not be blank or guessed: {line}"
            );
        }
        // Field-scoped on purpose: the rendered line also carries `cwd=…`, and a workspace
        // path may contain a branch's name without the probe having read one.
        assert_ne!(field(&line, "branch"), "master", "{line}");
        assert_ne!(field(&line, "branch"), "main", "{line}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_git_that_cannot_be_run_is_stated_rather_than_reported_as_a_clean_tree() {
        let root = scratch("nogit");
        let facts = probe_with(
            "git-that-is-not-installed-anywhere",
            STATUS_ARGS,
            &root.to_string_lossy(),
        );
        let line = facts.render();
        match &facts.git {
            GitState::Unknown(why) => assert!(
                why.contains("no runnable git"),
                "a missing executable is its own fact: {why}"
            ),
            other => panic!("nothing ran: {other:?}"),
        }
        assert_eq!(field(&line, "branch"), "unavailable", "{line}");
        assert_eq!(field(&line, "staged"), "unavailable", "{line}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_git_that_ran_and_failed_quotes_its_own_exit_code() {
        let root = scratch("failing");
        // A real git, asked a question it refuses: the failure path is exercised without
        // pretending an executable is missing.
        let facts = probe_with(
            "git",
            &[
                "--no-optional-locks",
                "status",
                "--porcelain=v1",
                "--there-is-no-such-flag",
            ],
            &root.to_string_lossy(),
        );
        let line = facts.render();
        match &facts.git {
            GitState::Unknown(why) => {
                assert!(why.contains("git status failed with exit code"), "{why}");
            }
            other => panic!("a refused command is not a clean tree: {other:?}"),
        }
        assert_eq!(field(&line, "unstaged"), "unavailable", "{line}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_directory_that_does_not_exist_is_stated_rather_than_probed() {
        let line = line("Z:/pet-no-such-directory-p2-3");
        assert!(line.contains("is not a readable directory"), "{line}");
        assert_eq!(field(&line, "branch"), "unavailable", "{line}");
    }

    #[test]
    fn a_harness_that_named_no_working_directory_says_that() {
        let line = line("   ");
        assert!(line.contains("named no working directory"), "{line}");
        assert_eq!(field(&line, "staged"), "unavailable", "{line}");
    }

    #[test]
    fn a_probe_that_never_returned_leaves_a_line_that_says_so() {
        let line = unprobed("D:/some/where");
        assert!(line.contains("cwd=D:/some/where"), "{line}");
        assert!(line.contains("did not finish"), "{line}");
        assert_eq!(field(&line, "branch"), "unavailable", "{line}");
    }

    // -----------------------------------------------------------------------------------------
    // ⑤ (d): a truncated count is never presented as a complete one
    // -----------------------------------------------------------------------------------------

    #[test]
    fn a_status_that_does_not_fit_the_cap_reports_lower_bounds_and_never_a_whole_count() {
        let repo = repository("capped");
        repo.write("tracked.txt", "one\nchanged\nthree\n");
        repo.write("untracked.txt", "new\n");
        // The whole answer first: two dirty entries, everything counted.
        let whole = probe_for_test(&repo.root.to_string_lossy());
        match &whole.git {
            GitState::WorkTree(tree) => {
                assert_eq!(tree.unstaged, 1, "{}", whole.render());
                assert_eq!(tree.untracked, 1, "{}", whole.render());
                assert!(!tree.counts_are_lower_bounds, "{}", whole.render());
            }
            other => panic!("{other:?}"),
        }
        // Then the same repository read through a cap that lands inside its entries: the counts
        // can only be lower bounds, and the line has to say so instead of printing what it saw.
        let cut = probe_capped("git", STATUS_ARGS, &repo.root.to_string_lossy(), 20);
        let line = cut.render();
        match &cut.git {
            GitState::WorkTree(tree) => assert!(
                tree.counts_are_lower_bounds,
                "a status read through a 20-byte cap is not a complete count: {line}"
            ),
            other => panic!("still a working tree: {other:?} in {line}"),
        }
        assert!(line.contains('+'), "each count is marked: {line}");
        assert!(
            line.contains("counts are lower bounds"),
            "the line states it in words as well as marks: {line}"
        );
        assert!(
            !line.contains("untracked=1 ·"),
            "the truncated read must not report the whole count: {line}"
        );
        // And a cap that lands inside the header: half a branch name is not a name, so the whole
        // reading is withheld rather than the fragment reported.
        let clipped = probe_capped("git", STATUS_ARGS, &repo.root.to_string_lossy(), 8);
        let clipped_line = clipped.render();
        match &clipped.git {
            GitState::Unknown(why) => assert!(
                why.contains("cut off before its first line ended"),
                "{clipped_line}"
            ),
            other => panic!("a half header is not a repository state: {other:?}"),
        }
        assert!(
            !clipped_line.contains("branch=probe"),
            "no fragment of a branch name reaches the line: {clipped_line}"
        );
        cleanup(&repo);
    }

    #[test]
    fn a_cut_off_status_output_is_reported_as_a_lower_bound() {
        // The cap is 256 KiB, so a status that really reaches it needs thousands of files; the
        // flag itself is what is under test here — and the probe's own `kept < stdout.len()`
        // decides it, which `the_porcelain_columns_are_counted_separately` exercises separately.
        let cut = EnvironmentFacts {
            cwd: "D:/work".to_string(),
            git: GitState::WorkTree(WorkTree {
                branch: Branch::Named("main".to_string()),
                head: Head::Commit {
                    hash: "abc1234".to_string(),
                    subject: "a commit".to_string(),
                },
                staged: 0,
                unstaged: 7000,
                untracked: 12,
                counts_are_lower_bounds: true,
            }),
        }
        .render();
        assert!(cut.contains("unstaged=7000+"), "{cut}");
        assert!(cut.contains("untracked=12+"), "{cut}");
        assert!(
            cut.contains("counts are lower bounds"),
            "a truncated count states that it is one: {cut}"
        );
        let whole = EnvironmentFacts {
            cwd: "D:/work".to_string(),
            git: GitState::WorkTree(WorkTree {
                branch: Branch::Named("main".to_string()),
                head: Head::NoneYet,
                staged: 2,
                unstaged: 0,
                untracked: 1,
                counts_are_lower_bounds: false,
            }),
        }
        .render();
        assert!(!whole.contains("lower bounds"), "{whole}");
        assert!(!whole.contains('+'), "{whole}");
        assert_eq!(field(&whole, "staged"), "2", "{whole}");
        assert_eq!(field(&whole, "untracked"), "1", "{whole}");
    }

    #[test]
    fn the_porcelain_columns_are_counted_separately() {
        let text = "\
## main...origin/main [ahead 2]
M  staged-only.txt
 M unstaged-only.txt
MM both.txt
A  added.txt
?? untracked.txt
?? also-untracked.txt
";
        let reading = read_status(text).expect("the header is there");
        assert_eq!(
            reading.staged, 3,
            "M, MM and A have a non-blank index column"
        );
        assert_eq!(
            reading.unstaged, 2,
            " M and MM have a non-blank worktree column"
        );
        assert_eq!(reading.untracked, 2, "?? is its own bucket");
        assert!(!reading.no_commits);
        match reading.branch {
            HeaderBranch::Named(name) => assert_eq!(name, "main"),
            HeaderBranch::Detached => panic!("main is a branch"),
        }
    }

    #[test]
    fn the_header_is_read_for_both_a_branch_and_a_detached_head() {
        assert!(matches!(
            read_header_branch("main"),
            HeaderBranch::Named(name) if name == "main"
        ));
        assert!(matches!(
            read_header_branch("feature/x...origin/feature/x [behind 3]"),
            HeaderBranch::Named(name) if name == "feature/x"
        ));
        assert!(matches!(
            read_header_branch("HEAD (no branch)"),
            HeaderBranch::Detached
        ));
        // No header at all is not a repository state this code will guess at.
        assert!(read_status(" M file.txt\n").is_none());
        // An unborn branch's header names the branch and says there is no commit yet.
        let unborn = read_status("## No commits yet on fresh\n").expect("header");
        assert!(unborn.no_commits);
        assert!(matches!(
            unborn.branch,
            HeaderBranch::Named(name) if name == "fresh"
        ));
    }

    #[test]
    fn a_long_commit_subject_is_cut_and_says_how_much_was_left_out() {
        let long = "x".repeat(SUBJECT_MAX_CHARS + 12);
        let repo = repository("long-subject");
        repo.write("tracked.txt", "one\ntwo\nthree\nfour\n");
        repo.git(&["commit", "--quiet", "-a", "-m", &long]);
        let facts = probe_for_test(&repo.root.to_string_lossy());
        let line = facts.render();
        assert!(
            line.contains("…(+12 chars)"),
            "the cut is marked with its size: {line}"
        );
        match &facts.git {
            GitState::WorkTree(tree) => match &tree.head {
                Head::Commit { hash, subject } => {
                    assert!(!hash.is_empty(), "the address survives the cut: {line}");
                    assert!(
                        !subject.ends_with('x') || subject.chars().count() > SUBJECT_MAX_CHARS,
                        "{line}"
                    );
                }
                other => panic!("{other:?} in {line}"),
            },
            other => panic!("{other:?}"),
        }
        cleanup(&repo);
    }

    #[test]
    fn a_directory_too_long_for_the_line_keeps_its_tail_and_is_marked() {
        let long = format!("D:/{}", "segment/".repeat(40));
        let bounded = bound_cwd(&long);
        assert!(bounded.starts_with('…'), "{bounded}");
        assert!(bounded.ends_with("segment/"), "{bounded}");
        assert!(bounded.chars().count() <= CWD_MAX_CHARS + 1, "{bounded}");
    }

    #[test]
    fn the_whole_line_has_a_ceiling_even_if_every_field_is_at_its_own() {
        let facts = EnvironmentFacts {
            cwd: format!("D:/{}", "a".repeat(10_000)),
            git: GitState::Unknown("b".repeat(10_000)),
        };
        let line = facts.render();
        assert!(
            line.chars().count() <= LINE_MAX_CHARS + 1,
            "{} characters",
            line.chars().count()
        );
        assert!(line.ends_with('…'), "{line}");
    }

    #[test]
    fn the_line_is_one_line_and_names_every_field_in_one_fixed_order() {
        let line = line("Z:/pet-no-such-directory-p2-3");
        assert_eq!(line.lines().count(), 1, "{line}");
        let positions: Vec<usize> = [
            "cwd=",
            "branch=",
            "last commit=",
            "staged=",
            "unstaged=",
            "untracked=",
        ]
        .iter()
        .map(|name| {
            line.find(name)
                .unwrap_or_else(|| panic!("{name} is missing from {line}"))
        })
        .collect();
        let mut sorted = positions.clone();
        sorted.sort_unstable();
        assert_eq!(
            positions, sorted,
            "the field order is part of the contract: {line}"
        );
        assert!(line.starts_with(MARKER), "{line}");
    }
}
