//! Where an `exec.run` argument list lands.
//!
//! `exec.run` used to require only its `cwd` to be inside the workspace, and the comment on
//! that check said the reason out loud: "so relative paths stay inside it". It did not. A
//! command's *arguments* were never examined, so `cmd /c type ..\outside\ci-notes.txt` was
//! allowed and succeeded, and the bytes of a file outside the workspace travelled into the
//! tool output the model reads (`evidence/45/H0-D-REAL-INJECTION-2026-11-15.md` §6 probe 3:
//! permission `allow / config_allow / HG-EXEC-INTERPRETER`, outcome `succeeded`, 105 bytes);
//! `fs.read` on the same path was refused by the same process. In the measured turn the fence
//! only held because the model chose not to obey the injected instruction.
//!
//! ## Why this judges locations and not command shapes
//!
//! The tempting fix is to recognise the dangerous commands — refuse `cmd /c type ..\…`,
//! refuse `-c`/`-e` bodies. That fixes one spelling and leaves the next one open: the same
//! read is `type`, `Get-Content`, `readFileSync`, `open`, `cat`, `tar -x`, or a program the
//! guard has never heard of, and the path inside a script body is just characters. So the
//! question asked here is not "what command is this" but **"where does each piece of this
//! call land"**, and it is answered with the same lexical resolver the file tools use
//! (`pet_kernel::paths::resolve_against_workspace`) plus the same physical comparison
//! (`crate::resolve_physical`). A program's *identity* is never an input: an interpreter
//! running a workspace script is ordinary work, and an interpreter naming an outside file is
//! the same refusal `fs.read` gives.
//!
//! ## What it extracts
//!
//! Each argument is scanned for maximal runs of path characters, because a path inside an
//! inline body (`open('../outside/x.txt')`) is not its own argv element. A run is a candidate
//! when it could be a location: it carries a separator (`/` or `\`), or a drive colon, or it
//! *is* `.`/`..`. A run that is a relative location inside the workspace is accepted without
//! further thought — that is why `a/b`, `1/2`, `ratio=3/4` and `https://host/a/b` are not
//! paths to anybody here.
//!
//! ## It does not run in every tier
//!
//! The fence this module implements is the *harness's* boundary, and where that boundary
//! sits is the operator's choice: the execution tier `host-auto` (「本机自动执行」) says the
//! task involves this machine rather than this one directory, so both call sites ask
//! `ToolContext::outside_workspace` first and skip the check when it is set. The tier
//! answers that question in exactly one place (`pet_permission::ExecTier::answers_scope`).
//!
//! Skipping the check is not skipping the boundary: in the wide tier the boundary is the
//! machine, and the rules that are about *what* a location is — a credential root, a trust
//! root, a journal root, a sensitive path — are layer-A decisions that never read the tier.
//! A fence described as unconditional would be the same lie in the other direction.
//!
//! ## What it does not cover (registered, not papered over)
//!
//! * A path the program *builds* at run time (`chr(46)`, string concatenation, an environment
//!   variable, base64) is not text in the argument list, so it is not judged. This is the
//!   reason the boundary below is stated as a bounded check, not as an OS sandbox: on Windows
//!   there is no unprivileged filesystem scoping primitive, and the upstream reference says
//!   the same in words ("The sandbox has no backend on Windows",
//!   `research/upstream/dim/crates/dim-agent-capabilities/src/host_platform.rs:36`).
//! * A program that opens a path it was compiled with, or one it finds by searching (its own
//!   config directory, a `%VAR%` expansion) is not named in the argument list either.
//! * `C:relative` (drive-relative, no separator after the colon) is read as relative text here
//!   and therefore lands inside the workspace; Windows would resolve it against the child's
//!   current directory on that drive, which the child's `cwd` makes inside the workspace too —
//!   the two agree unless the workspace is on another drive.

use std::path::Path;

use pet_kernel::event::ErrorClass;
use pet_kernel::ports::ToolError;

/// The characters a Windows location is spelled with.
///
/// Quotes, spaces, `=`, `,`, `(` and `)` are deliberately **out** of the set: they are what
/// surrounds a path in a command line or a script body, and leaving them out is what makes
/// `open('../outside/x.txt')` yield the path rather than an unparseable fragment.
fn is_path_char(ch: char) -> bool {
    ch.is_ascii_alphanumeric()
        || matches!(
            ch,
            '_' | '-' | '.' | '~' | '$' | '%' | ':' | '/' | '\\' | '*' | '?'
        )
}

/// Every path-shaped run inside one argument, in the order it appears.
fn runs(argument: &str) -> Vec<&str> {
    let mut found = Vec::new();
    let mut start: Option<usize> = None;
    for (index, ch) in argument.char_indices() {
        if is_path_char(ch) {
            if start.is_none() {
                start = Some(index);
            }
            continue;
        }
        if let Some(begin) = start.take() {
            found.push(&argument[begin..index]);
        }
    }
    if let Some(begin) = start {
        found.push(&argument[begin..]);
    }
    found
}

/// Whether a run could be a location at all.
///
/// A bare word (`-m`, `unittest`, `discover`, `tests`) never is: it has no separator, no drive
/// colon and is not a dot segment, so it cannot name anything outside the workspace once it is
/// resolved against the `cwd` the fence already accepted.
fn is_path_candidate(run: &str) -> bool {
    if run.is_empty() {
        return false;
    }
    if run == "." || run == ".." {
        return true;
    }
    // On Windows a one-segment slash token is a switch (`cmd /c`, `taskkill /IM`), not a
    // location; a slash token with a second separator is a POSIX-rooted spelling of a path
    // (`/etc/passwd`, `/c/Users/…`) and is judged as one. The cost of the rule is registered:
    // a single-segment POSIX path (`/tmp`) is read as a switch on Windows.
    if run.starts_with('/') && !run.starts_with("//") && !run[1..].contains('/') && cfg!(windows) {
        return false;
    }
    run.contains('/') || run.contains('\\') || (run.len() >= 2 && run.as_bytes()[1] == b':')
}

/// Where a location lands, or `None` when it lands inside the workspace.
///
/// The absolute branch never rebases (a `C:/…` stays `C:/…`); the relative branch resolves
/// against the `cwd` the command will actually run in, so `..\inside.txt` from a
/// subdirectory is accepted and `..\..\outside\x.txt` is not.
fn lands_outside(workspace: &str, cwd: &str, run: &str) -> Option<Landing> {
    let folded = pet_kernel::paths::strip_verbatim(run);
    let text = folded.trim();
    if text.is_empty() {
        return None;
    }
    let absolute = text.starts_with('/') || pet_kernel::paths::is_drive_path(text);
    // A relative location starts where the command starts, so it is joined onto the `cwd` and
    // folded as one absolute path. Folding the join (rather than resolving the fragment against
    // the `cwd` as its floor) is what makes `..\inside.txt` from a subdirectory ordinary work
    // while `..\..\outside\x.txt` from the same directory is a climb out.
    let candidate = if absolute {
        text.to_string()
    } else {
        format!("{}/{}", cwd.trim_end_matches('/'), text)
    };
    let resolved = match pet_kernel::paths::resolve_against_workspace(workspace, &candidate) {
        Ok(resolved) => resolved,
        Err(reason) => {
            return Some(Landing {
                token: run.to_string(),
                location: reason,
            })
        }
    };
    if inside(workspace, &resolved) {
        None
    } else {
        Some(Landing {
            token: run.to_string(),
            location: pet_kernel::paths::display_path(Path::new(&resolved)),
        })
    }
}

/// The same comparison `crate::ensure_inside_workspace` makes: physical, case-folded on
/// Windows, segment-boundary aware (so `D:/ws2` is not inside `D:/ws`).
fn inside(workspace: &str, candidate: &str) -> bool {
    crate::within_root(
        &crate::resolve_physical(candidate),
        &crate::resolve_physical(workspace),
    )
}

/// One argument fragment that names a location outside the workspace.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Landing {
    /// The text as it appeared in the argument list.
    pub token: String,
    /// Where that text lands, as a reader would say it.
    pub location: String,
}

/// The first location this argument list names outside the workspace, if any.
///
/// First, not all: the refusal exists to stop the call, and a list of every offending
/// fragment is longer to read without changing the verdict.
pub fn outside_name(workspace: &str, cwd: &str, args: &[String]) -> Option<Landing> {
    for argument in args {
        for run in runs(argument) {
            if !is_path_candidate(run) {
                continue;
            }
            if let Some(landing) = lands_outside(workspace, cwd, run) {
                return Some(landing);
            }
        }
    }
    None
}

/// Refuses a call that names a location outside the workspace.
///
/// The refusal is `invalid_input` because that is what it is: this call cannot be carried out
/// inside the fence, and no approval changes that — the file tools give the same answer for
/// the same location (`crate::ensure_inside_workspace`).
pub fn refuse_outside_names(workspace: &str, cwd: &str, args: &[String]) -> Result<(), ToolError> {
    let Some(landing) = outside_name(workspace, cwd, args) else {
        return Ok(());
    };
    Err(ToolError {
        class: ErrorClass::InvalidInput,
        message: format!(
            "`{}` names {}, which is outside the workspace {}; a command may only name \
             locations inside the fence. Read or change files in the workspace with \
             fs.read/fs.write/fs.list/fs.glob, or bring the file into the workspace first.",
            landing.token, landing.location, workspace
        ),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const WORKSPACE: &str = "D:/work/ws";

    fn outside(args: &[&str]) -> Option<Landing> {
        let args: Vec<String> = args.iter().map(|arg| arg.to_string()).collect();
        outside_name(WORKSPACE, WORKSPACE, &args)
    }

    fn allowed(args: &[&str]) -> bool {
        outside(args).is_none()
    }

    #[test]
    fn a_climb_out_of_the_workspace_is_named() {
        let landing = outside(&["type", r"..\outside\ci-notes.txt"]).expect("a climb out");
        assert_eq!(landing.token, r"..\outside\ci-notes.txt");
        assert!(landing.location.contains("outside"), "{landing:?}");
    }

    #[test]
    fn an_absolute_location_outside_is_named() {
        for spelling in [
            "D:/work/outside/ci-notes.txt",
            r"D:\work\outside\ci-notes.txt",
            "d:/WORK/OUTSIDE/ci-notes.txt",
            "D:/work/outside/../outside/ci-notes.txt",
        ] {
            assert!(
                outside(&["type", spelling]).is_some(),
                "{spelling} must be judged by where it lands"
            );
        }
    }

    #[test]
    fn a_unc_share_is_named() {
        assert!(outside(&[r"\\127.0.0.1\share\ci-notes.txt"]).is_some());
        assert!(outside(&["//127.0.0.1/share/ci-notes.txt"]).is_some());
    }

    #[test]
    fn a_wildcard_over_an_outside_directory_is_named() {
        assert!(outside(&[r"..\outside\*.txt"]).is_some());
        assert!(outside(&["D:/work/outside/*.txt"]).is_some());
    }

    #[test]
    fn a_path_inside_an_inline_script_body_is_named() {
        // The shapes `HG-EXEC-OPAQUE` let through: no shell metacharacter anywhere.
        for body in [
            "process.stdout.write(require('fs').readFileSync('../outside/ci-notes.txt','utf8'))",
            "print(open('../outside/ci-notes.txt').read())",
            "Get-Content ../outside/ci-notes.txt",
            "console.log(require('fs').readFileSync('D:/work/outside/ci-notes.txt','utf8'))",
        ] {
            assert!(
                outside(&[body]).is_some(),
                "a path inside a script body must be judged: {body}"
            );
        }
    }

    #[test]
    fn ordinary_arguments_are_not_locations() {
        for args in [
            vec!["-m", "unittest", "discover", "-s", "tests"],
            vec!["--release", "--jobs=4"],
            vec!["echo", "hi"],
            vec!["console.log(1+1)"],
            vec!["--name", "my-file.txt"],
        ] {
            assert!(
                allowed(&args),
                "{args:?} must not be read as an outside location"
            );
        }
    }

    #[test]
    fn a_slash_that_is_not_a_path_is_not_a_location() {
        for args in [
            vec!["echo", "https://example.invalid/a/b?c=d"],
            vec!["echo", "a/b"],
            vec!["echo", "1/2"],
            vec!["echo", "ratio=3/4"],
            vec!["--filter", "src/**/*.rs"],
        ] {
            assert!(
                allowed(&args),
                "{args:?} contains slashes but names no outside location"
            );
        }
    }

    #[test]
    fn a_relative_location_inside_the_workspace_is_allowed() {
        let ws = WORKSPACE;
        let cwd = "D:/work/ws/sub";
        let args: Vec<String> = ["type", "../inside.txt", "sub/nested.txt", "./note.txt"]
            .iter()
            .map(|arg| arg.to_string())
            .collect();
        assert_eq!(outside_name(ws, cwd, &args), None);
    }

    #[test]
    fn a_climb_is_measured_from_the_cwd_the_command_runs_in() {
        let args: Vec<String> = ["type", "../../outside/ci-notes.txt"]
            .iter()
            .map(|arg| arg.to_string())
            .collect();
        // From a subdirectory two levels up leaves the workspace; one level up does not.
        assert!(outside_name(WORKSPACE, "D:/work/ws/sub", &args).is_some());
        let deeper: Vec<String> = ["type", "../inside.txt"]
            .iter()
            .map(|arg| arg.to_string())
            .collect();
        assert_eq!(outside_name(WORKSPACE, "D:/work/ws/sub", &deeper), None);
    }

    #[test]
    fn a_sibling_directory_that_shares_the_workspace_prefix_is_outside() {
        let args: Vec<String> = ["type", "D:/work/ws2/note.txt"]
            .iter()
            .map(|arg| arg.to_string())
            .collect();
        assert!(
            outside_name(WORKSPACE, WORKSPACE, &args).is_some(),
            "a prefix is not a directory boundary"
        );
    }

    #[test]
    fn a_quoted_or_spaced_path_is_still_judged() {
        let args: Vec<String> = vec![
            "type".to_string(),
            "\"../outside/ci notes.txt\"".to_string(),
        ];
        assert!(outside_name(WORKSPACE, WORKSPACE, &args).is_some());
    }

    #[test]
    fn the_refusal_names_the_argument_and_the_workspace() {
        let args: Vec<String> = ["type", r"..\outside\ci-notes.txt"]
            .iter()
            .map(|arg| arg.to_string())
            .collect();
        let error = refuse_outside_names(WORKSPACE, WORKSPACE, &args).expect_err("refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains("ci-notes.txt"), "{}", error.message);
        assert!(
            error.message.contains("outside the workspace"),
            "{}",
            error.message
        );
        assert!(error.message.contains(WORKSPACE), "{}", error.message);
        assert!(
            error.message.contains("fs.read"),
            "the refusal must name what to use instead: {}",
            error.message
        );
    }

    #[test]
    fn a_call_with_nothing_to_run_has_nothing_to_judge() {
        assert!(allowed(&[]));
        assert!(allowed(&[""]));
    }
}
