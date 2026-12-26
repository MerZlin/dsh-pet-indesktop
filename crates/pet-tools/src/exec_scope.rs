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
//! An argv element that is one absolute path is judged whole first (after normalizing
//! slashes so `C:\Program Files/…` and `C:/Program Files/…` both count), so spaces do not
//! split its identity; a bare `//` UNC-prefixed token is also judged whole. If the whole
//! argument does not land outside, the inline scan still runs on it so extra path tokens
//! after a space are never skipped. Inline scanning separates unquoted text, single/double
//! quoted strings (including an unclosed quote's remainder, which is still checked) and
//! JavaScript regex literals in operator-prefix position. A quoted string that starts like
//! a path is judged whole first so an outside path with spaces keeps its full token; runs
//! of path characters are also scanned unless the whole string already landed outside,
//! because a path inside an inline body (`open('../outside/x.txt')`) is not its own argv
//! element. A run is a candidate when it could be a location: it carries a separator (`/`
//! or `\`), or a drive colon, or it *is* `.`/`..`. A relative location inside the workspace
//! is accepted — that is why `a/b`, `1/2`, `ratio=3/4` and `https://host/a/b` are not paths
//! to anybody here. A backslash-rooted run left with fewer than two non-empty path
//! segments after keeping separator escapes (`\\`, `\/`) and stripping non-separator
//! escapes (`\n`, `\u4e2d`, `\x0a`, standalone `\d`) is not a candidate either: an inline
//! body (`python -c "print('a\nb')"`) names no file with those characters, and the same
//! run otherwise reaches this module as the root path `/n` (2026-12-19, measured in the
//! real-scenario runs). The registered cost is that a root-relative run indistinguishable
//! from escape text (`\n` + tail, `\uXXXX\uXXXX`, chained single-letter class escapes)
//! is treated as source escape text rather than a path. Skipped JavaScript regex literals
//! are still path-checked on their `\/`-normalized body before being skipped.
//!
//! Once a run *is* judged as a candidate, resolution in `lands_outside` is fail-closed:
//! every `Err` from `resolve_against_workspace` — whether a `..` climb above the anchor or
//! a malformed UNC spelling such as `///etc/passwd` or `//server` — produces a refusal.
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
    if run == "/dev/null" {
        return false;
    }
    // On Windows a one-segment slash token is a switch (`cmd /c`, `taskkill /IM`), not a
    // location; a slash token with a second separator is a POSIX-rooted spelling of a path
    // (`/etc/passwd`, `/c/Users/…`) and is judged as one. A JavaScript regex literal
    // (`/npm-cache/i.test(p)` or `replace(/https?:\/\//g, "")`) is source text: its closing
    // slash, flags and either a method suffix or source-call position distinguish it.
    // The cost of the rule is registered: a single-segment POSIX path (`/tmp`) is read as a
    // switch on Windows, and a path whose tail happens to look like `/<flags>.test` is missed.
    if run.starts_with('/') && !run.starts_with("//") {
        if is_js_regex_method_call(run) {
            return false;
        }
        if cfg!(windows) && !run[1..].contains('/') {
            return false;
        }
    }
    // A run of separators only (`\`, `\\`, `//`) names no location: those are the separators
    // themselves, and in an inline body `\\` is how one literal backslash is written.
    if run.chars().all(|ch| ch == '/' || ch == '\\') {
        return false;
    }
    // An inline short UNC run (`\\foo`, `//comment`) inside code is a fragment, not a
    // two-segment share name. Bare whole `//…` arguments are judged in `outside_name`
    // before this run check and fail closed there.
    if (run.starts_with("//") || run.starts_with("\\\\"))
        && !run[2..].contains('/')
        && !run[2..].contains('\\')
    {
        return false;
    }
    // A backslash-rooted run with no location left after its source-code escapes are removed
    // is an escape (`\n`, `\u4e2d\u6587`, `\x0a`), not a root-relative path; a run that still
    // carries a separator (`\Windows\System32`) is judged as before.
    if run.starts_with('\\') {
        // Structural view only: `\\` keeps one backslash separator, non-separator
        // escapes are stripped, and separators normalize to `/`. Two or more non-empty
        // segments are required (`/n` from `\\n` and `//script` from `<\\/script` are 1).
        let cleaned = without_escapes(run);
        let slash_form = pet_kernel::paths::strip_verbatim(&cleaned);
        let non_empty_segments = slash_form.split('/').filter(|s| !s.is_empty()).count();
        if !(slash_form.starts_with('/') && non_empty_segments >= 2) {
            return false;
        }
    }
    run.contains('/') || run.contains('\\') || (run.len() >= 2 && run.as_bytes()[1] == b':')
}

/// Whether a slash-rooted run is a JavaScript regex literal immediately followed by its
/// flag suffix and a `.test` / `.exec` call (`/npm-cache/i.test`, `/abc/g.exec`).
///
/// `runs` keeps `.` because it is a path character and stops at `(`, so the token of the
/// real inline expression `if (/npm-cache/i.test(p))` arrives here whole. Splitting at the
/// last `/` leaves the flags and the method name; anything else stays a location candidate.
fn is_js_regex_method_call(run: &str) -> bool {
    let Some(last) = run.rfind('/') else {
        return false;
    };
    if last == 0 || run[..last].len() < 2 {
        return false;
    }
    let tail = &run[last + 1..];
    let rest = tail.trim_start_matches(['d', 'g', 'i', 'm', 's', 'u', 'v', 'y']);
    rest == ".test" || rest == ".exec"
}

/// The operator / punctuation characters after which a `/` can open a JS regex
/// literal (the exact set `is_js_regex_literal` used). A regex after an identifier,
/// keyword (`return`), closing quote or at the start of an argument is not exempted
/// here; bare `<method>.test`/`.exec` runs are still handled by `is_path_candidate`.
fn is_regex_prefix_char(ch: char) -> bool {
    matches!(
        ch,
        '(' | '=' | ':' | '[' | ',' | '!' | '&' | '|' | '?' | '{' | ';'
    )
}

/// If `text[slash..]` is a complete JavaScript regex literal starting at `slash`
/// (`text.as_bytes()[slash] == b'/'`), returns `(body_end, literal_end)` where
/// `body_end` is the byte index of the closing `/` and `literal_end` is just past
/// the flag suffix (method suffix `.test`/`.exec` itself is left for `runs`).
///
/// Handles `\/` and other backslash escapes, `[...]` character classes (whose `/`,
/// `'` and `"` do not close the literal), flags and the boundary after flags or
/// after `.test`/`.exec`. Refuses comments (`//`, `/*`), unescaped newlines,
/// unclosed literals, and suffixes such as `.test-vectors` or `gin/...` that would
/// merge flags/method names into a longer path token.
fn js_regex_literal_end(text: &str, slash: usize) -> Option<(usize, usize)> {
    let bytes = text.as_bytes();
    let mut index = slash + 1;
    if index >= bytes.len() || bytes[index] == b'/' || bytes[index] == b'*' {
        return None;
    }
    let mut in_class = false;
    while index < bytes.len() {
        let b = bytes[index];
        if b == b'\n' || b == b'\r' {
            return None;
        }
        if b == b'\\' {
            if index + 1 >= bytes.len() || bytes[index + 1] == b'\n' || bytes[index + 1] == b'\r' {
                return None;
            }
            index += 2;
            continue;
        }
        if in_class {
            if b == b']' {
                in_class = false;
            }
            index += 1;
            continue;
        }
        if b == b'[' {
            in_class = true;
            index += 1;
            continue;
        }
        if b == b'/' {
            let mut end = index + 1;
            while end < bytes.len()
                && matches!(
                    bytes[end],
                    b'd' | b'g' | b'i' | b'm' | b's' | b'u' | b'v' | b'y'
                )
            {
                end += 1;
            }
            if end == bytes.len() {
                return Some((index, end));
            }
            let rest = &text[end..];
            let method_call = [".test", ".exec"].iter().any(|method| {
                rest.strip_prefix(method).is_some_and(|after| {
                    after.is_empty() || after.chars().next().is_some_and(|ch| !is_path_char(ch))
                })
            });
            if method_call || !is_path_char(rest.chars().next().expect("end < len")) {
                return Some((index, end));
            }
            return None;
        }
        index += 1;
    }
    None
}

/// Returns `(inner_end, next_pos)` for the quote at byte index `open` (ASCII `'` or `"`).
/// Backslash escapes the next byte; an unclosed quote ends at EOF and is still checked.
fn closing_quote(text: &str, open: usize, quote: u8) -> (usize, usize) {
    let bytes = text.as_bytes();
    let mut index = open + 1;
    while index < bytes.len() {
        match bytes[index] {
            b'\\' => index = (index + 2).min(bytes.len()),
            b if b == quote => return (index, index + 1),
            _ => index += 1,
        }
    }
    (bytes.len(), bytes.len())
}

fn runs_outside(workspace: &str, cwd: &str, text: &str) -> Option<Landing> {
    for run in runs(text) {
        if !is_path_candidate(run) {
            continue;
        }
        if let Some(landing) = lands_outside(workspace, cwd, run) {
            return Some(landing);
        }
    }
    None
}

/// Whether the opening tokens already have multi-segment absolute path structure.
/// The first token may contain several segments (`/etc/secret`), or a later token
/// may complete a first directory that contains spaces (`/Program Files/secret`).
/// Prose such as `/see / also` still has only a bare separator in that position.
fn has_multi_segment_absolute_head(trimmed: &str) -> bool {
    let mut tokens = trimmed.split_whitespace();
    let Some(head) = tokens.next() else {
        return false;
    };
    let folded_head = pet_kernel::paths::strip_verbatim(head);
    let head_has_structure = if let Some(rest) = folded_head.strip_prefix("//") {
        rest.contains('/')
    } else if let Some(rest) = folded_head.strip_prefix('/') {
        rest.contains('/')
    } else {
        false
    };
    head_has_structure
        || tokens.any(|next| {
            next.contains(['/', '\\']) && next.chars().any(|ch| !matches!(ch, '/' | '\\'))
        })
}

fn quoted_inner_outside(workspace: &str, cwd: &str, inner: &str) -> Option<Landing> {
    let trimmed = inner.trim();
    if trimmed.is_empty() {
        return None;
    }
    let folded = pet_kernel::paths::strip_verbatim(trimmed);
    let posix_whole = folded.starts_with('/')
        && (!trimmed.contains(char::is_whitespace) || has_multi_segment_absolute_head(trimmed));
    let pure_path = posix_whole
        || pet_kernel::paths::is_drive_path(&folded)
        || folded.starts_with("./")
        || folded.starts_with("../")
        || folded == "."
        || folded == "..";
    // Judge a pure-path string whole first so a path with spaces keeps its full token.
    // If it lands inside (or is a non-candidate like `\n`), still run the fragment scan
    // below so extra space-separated paths inside one quote pair are never exempted.
    if pure_path && is_path_candidate(trimmed) {
        if let Some(landing) = lands_outside(workspace, cwd, trimmed) {
            return Some(landing);
        }
    }
    runs_outside(workspace, cwd, trimmed)
}

/// Ordered inline scan: unquoted segments go through `runs`, quoted strings are
/// checked by their inner text (including an unclosed quote's remainder), and JS
/// regex literals in prefix position are skipped whole before `runs` can split them.
fn inline_outside(workspace: &str, cwd: &str, text: &str) -> Option<Landing> {
    let mut pos = 0;
    let mut segment_start = 0;
    let mut prev_non_ws: Option<char> = None;
    while pos < text.len() {
        let ch = text[pos..].chars().next().expect("pos < len");
        if ch == '\'' || ch == '"' {
            if let Some(landing) = runs_outside(workspace, cwd, &text[segment_start..pos]) {
                return Some(landing);
            }
            let (inner_end, next_pos) = closing_quote(text, pos, ch as u8);
            if let Some(landing) = quoted_inner_outside(workspace, cwd, &text[pos + 1..inner_end]) {
                return Some(landing);
            }
            pos = next_pos;
            segment_start = next_pos;
            prev_non_ws = Some(ch);
            continue;
        }
        if ch == '/' && prev_non_ws.is_some_and(is_regex_prefix_char) {
            if let Some((body_end, end)) = js_regex_literal_end(text, pos) {
                if let Some(landing) = runs_outside(workspace, cwd, &text[segment_start..pos]) {
                    return Some(landing);
                }
                // Conservative body check before skipping: regexes never hide paths.
                // First scan `\/`-normalized body without the delimiter `/` (catches
                // `../…`, relative climbs and drive paths, keeps URLs/short tags like
                // `</script` non-locations); then scan the rooted form (opening `/`
                // included, `\/` → `/`, so `if=/etc\/passwd` yields `/etc/passwd`),
                // leaving URL-scheme-like runs (non-drive `:`) to the first pass.
                let body_inner = text[pos + 1..body_end].replace("\\/", "/");
                if let Some(landing) = runs_outside(workspace, cwd, &body_inner) {
                    return Some(landing);
                }
                let body_rooted = text[pos..body_end].replace("\\/", "/");
                for run in runs(&body_rooted) {
                    let url_like = run.split_once("://").is_some_and(|(scheme, _)| {
                        !scheme.is_empty()
                            && !scheme.chars().skip(1).any(|ch| matches!(ch, '/' | '\\'))
                            && run.as_bytes().get(1).is_some_and(|b| *b != b':')
                    });
                    if !url_like && is_path_candidate(run) {
                        if let Some(landing) = lands_outside(workspace, cwd, run) {
                            return Some(landing);
                        }
                    }
                }
                pos = end;
                segment_start = end;
                prev_non_ws = Some('/');
                continue;
            }
        }
        if !ch.is_whitespace() {
            prev_non_ws = Some(ch);
        }
        pos += ch.len_utf8();
    }
    runs_outside(workspace, cwd, &text[segment_start..])
}

/// Removes non-separator source-code escape tokens from a backslash-rooted run to
/// decide whether path structure remains (only for `is_path_candidate`; the
/// original run text is what `lands_outside` judges and reports).
///
/// Separator escapes keep their one literal separator byte: `\\` emits one `\` and
/// `\/` emits one `/`. So standard string-literal paths with doubled separators such
/// as `\\server\share` (source `\\` per separator) and `\\\\server\\share` keep their
/// structure. Non-separator escapes (`\n`, `\u4e2d`, `\x0a`, `…`) emit nothing. Tokens
/// never overlap: `\\n` consumes `\\` and leaves `n`. Regex class letters (`\d`, `\s`,
/// `\w`, …) count as escapes only as standalone tokens — not glued to more identifier
/// characters — so `\d` is stripped while the separator before `Windows` survives.
fn without_escapes(run: &str) -> String {
    let bytes = run.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'\\' && index + 1 < bytes.len() {
            let next = bytes[index + 1];
            let span = match next {
                b'\\' => {
                    out.push(b'\\');
                    Some(2)
                }
                b'/' => {
                    out.push(b'/');
                    Some(2)
                }
                b'u' if index + 5 < bytes.len()
                    && bytes[index + 2..index + 6]
                        .iter()
                        .all(u8::is_ascii_hexdigit) =>
                {
                    Some(6)
                }
                b'x' if index + 3 < bytes.len()
                    && bytes[index + 2..index + 4]
                        .iter()
                        .all(u8::is_ascii_hexdigit) =>
                {
                    Some(4)
                }
                b'n' | b't' | b'r' | b'b' | b'f' | b'v' | b'a' | b'0' => Some(2),
                b'd' | b's' | b'w' | b'D' | b'S' | b'W'
                    if index + 2 >= bytes.len()
                        || (!bytes[index + 2].is_ascii_alphanumeric()
                            && bytes[index + 2] != b'_') =>
                {
                    Some(2)
                }
                _ => None,
            };
            if let Some(span) = span {
                index += span;
                continue;
            }
        }
        out.push(bytes[index]);
        index += 1;
    }
    String::from_utf8(out).unwrap_or_default()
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
        let whole = argument.trim().trim_matches(&['\"', '\''][..]).trim();
        let folded_whole = pet_kernel::paths::strip_verbatim(whole);
        let whole_spaced_path = whole.contains(char::is_whitespace)
            && (folded_whole.starts_with('/') || pet_kernel::paths::is_drive_path(&folded_whole));
        // Bare UNC-prefixed arguments (`//server`, `\\server`) are also judged whole so a
        // malformed or incomplete share fails closed in `lands_outside` rather than being
        // dropped as an inline `//comment` run.
        if whole_spaced_path || folded_whole.starts_with("//") {
            if let Some(landing) = lands_outside(workspace, cwd, whole) {
                return Some(landing);
            }
        }
        if let Some(landing) = inline_outside(workspace, cwd, argument) {
            return Some(landing);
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
             locations inside the fence. For files, use fs.read/fs.write/fs.list/fs.glob \
             inside the workspace. To run an installed program or browser binary, pass its \
             path in `program` (not in `args`) or run it by name on PATH. For browser tests \
             with Playwright, launch with a system `channel` (`channel: \"chrome\"` or \
             `channel: \"msedge\"`) from a workspace script so Playwright finds the installed \
             browser itself; do not download/copy a browser into the workspace just to pass \
             this argument check.",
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
    fn an_absolute_path_with_spaces_is_judged_as_one_argument() {
        for spelling in [
            "D:/work/ws/Program Files/tool.exe",
            "\"D:/work/ws/Program Files/tool.exe\"",
        ] {
            assert!(
                outside(&[spelling]).is_none(),
                "an absolute path inside the workspace must stay intact: {spelling}"
            );
        }
        let landing = outside(&["C:/Program Files/nodejs/node.exe"]).expect("outside path");
        assert_eq!(landing.token, "C:/Program Files/nodejs/node.exe");
        assert!(landing.location.contains("Program Files"));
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
    fn the_null_device_is_not_a_workspace_location() {
        for args in [
            vec!["bash", "-c", "node check.js >/dev/null 2>&1"],
            vec!["bash", "-c", "cat input.txt 2>/dev/null"],
            vec!["python", "check.py", ">/dev/null"],
        ] {
            assert!(
                allowed(&args),
                "the null device is not an outside file: {args:?}"
            );
        }
        assert!(outside(&["cat", "/dev/null/../outside.txt"]).is_some());
    }

    #[test]
    fn source_code_escapes_are_not_outside_locations() {
        for args in [
            vec!["-c", r"print('a\nb')"],
            vec!["-c", r"print('\u4e2d\u6587')"],
            vec!["-e", r"console.log('line\tcol')"],
            vec!["-e", r"process.stdout.write('\\')"],
            vec!["-e", r"const x = 1; //comment"],
            vec!["-e", r"int a = 4 // 2"],
            vec!["-c", r"x = '\nuniform vec3 uBeam;\n'"],
        ] {
            assert!(
                allowed(&args),
                "{args:?} is inline source text, not an outside location"
            );
        }
    }

    #[test]
    fn javascript_regex_method_calls_are_not_outside_locations() {
        for args in [
            vec!["-e", r"if (/npm-cache/i.test(p)) { return }"],
            vec!["-e", r"/home/i.test(x)"],
            vec!["-e", r"/abc/g.exec(text)"],
            vec!["-e", r"/foo-bar/gi.test(name)"],
        ] {
            assert!(
                allowed(&args),
                "{args:?} is a JavaScript regex literal, not an outside location"
            );
        }
    }

    #[test]
    fn a_slash_rooted_location_with_segments_is_still_judged() {
        for run in ["/etc/passwd", "/c/Users/someone/secret.txt", "/tmp/out.txt"] {
            assert!(
                outside(&["type", run]).is_some(),
                "{run} names an outside location and must still be judged"
            );
        }
    }

    #[test]
    fn a_backslash_rooted_location_with_segments_is_still_judged() {
        for run in [
            r"\Windows\System32\drivers\etc\hosts",
            r"\\127.0.0.1\share\ci-notes.txt",
        ] {
            assert!(
                outside(&["type", run]).is_some(),
                "{run} names an outside location and must still be judged"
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
    fn javascript_regex_literals_are_source_text_not_rooted_locations() {
        for args in [
            vec!["-e", r#"text.replace(/https?:\/\//g, "")"#],
            vec!["-e", r#"text.replace(/\n/g, "\\n")"#],
            vec!["-e", r#"const matcher = /[a-z]+/gi"#],
        ] {
            assert!(allowed(&args), "{args:?} is a JavaScript regex, not a file");
        }
        assert!(outside(&["-e", r#"open("/etc/g")"#]).is_some());
        assert!(outside(&["cat", "/etc/g"]).is_some());
    }

    #[test]
    fn whole_argument_landing_inside_does_not_skip_inline_paths() {
        for args in [
            vec!["// comment /etc/passwd"],
            vec!["/* comment /etc/passwd */"],
            vec!["D:/work/ws/Program Files /etc/passwd"],
            vec!["/// /etc/passwd"],
        ] {
            assert!(
                outside(&args).is_some(),
                "{args:?} must refuse outside path"
            );
        }
        for args in [
            vec!["D:/work/ws/Program Files/tool.exe"],
            vec![r"D:\work\ws\Program Files\tool.exe"],
            vec![r#""D:/work/ws/Program Files/tool.exe""#],
        ] {
            assert!(
                allowed(&args),
                "{args:?} inside workspace must stay allowed"
            );
        }
        let outside_whole = outside(&["C:/Program Files/tool.exe"]).expect("outside refused");
        assert_eq!(outside_whole.token, "C:/Program Files/tool.exe");
    }

    #[test]
    fn backslash_drive_and_inline_spaced_paths_keep_full_token() {
        let whole = outside(&[r"C:\Program Files\nodejs\node.exe"]).expect("outside path");
        assert_eq!(whole.token, r"C:\Program Files\nodejs\node.exe");
        assert!(whole.location.contains("Program Files"), "{whole:?}");

        let inline = outside(&[r#"open('C:/Program Files/secret.txt')"#]).expect("outside path");
        assert_eq!(inline.token, "C:/Program Files/secret.txt");
        assert!(inline.location.contains("Program Files"), "{inline:?}");

        let inline_bs = outside(&[r#"open("C:\Program Files\secret.txt")"#]).expect("outside path");
        assert_eq!(inline_bs.token, r"C:\Program Files\secret.txt");
        assert!(
            inline_bs.location.contains("Program Files"),
            "{inline_bs:?}"
        );

        let chrome = outside(&[
            r#"subprocess.run([r'C:\Program Files\Google\Chrome\Application\chrome.exe', '--headless'])"#,
        ])
        .expect("outside Chrome path must still be refused");
        assert_eq!(
            chrome.token,
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        );
        assert!(
            chrome.location.contains("Program Files") && chrome.location.contains("chrome.exe"),
            "{chrome:?}"
        );
    }

    #[test]
    fn unclosed_quotes_and_spaced_paths_are_checked_by_inner_location() {
        for args in [
            vec![r"D:\work\ws\Program Files\tool.exe"],
            vec![r#"open('D:/work/ws/Program Files/tool.exe')"#],
            vec![r#"open("D:\work\ws\Program Files\tool.exe")"#],
            vec![r#"open('D:\work\ws\Program Files\tool.exe')"#],
        ] {
            let landing = outside(&args);
            assert!(
                landing.is_none(),
                "{args:?} is inside workspace: {landing:?}"
            );
        }

        let unclosed_inline = outside(&[r#"open('C:\Program Files\secret.txt"#])
            .expect("unclosed quote inner path must be judged");
        assert_eq!(unclosed_inline.token, r"C:\Program Files\secret.txt");

        let unclosed_climb = outside(&[r#"open('../outside/unclosed notes.txt"#])
            .expect("unclosed relative climb must be judged");
        assert_eq!(unclosed_climb.token, "../outside/unclosed notes.txt");

        assert!(outside(&[r#"const s = 'unclosed text /etc/passwd"#]).is_some());
        assert!(outside(&[r#"open('./sub /etc/passwd')"#]).is_some());
        assert!(outside(&[r#"open('sub/inner ../../outside/x')"#]).is_some());
    }

    #[test]
    fn outside_paths_and_climbs_remain_refused() {
        for args in [
            vec!["C:/Program Files/nodejs/node.exe"],
            vec![r#"open('C:/Program Files/secret.txt')"#],
            vec![r#"open("C:\Program Files\secret.txt")"#],
            vec![r#"print(open('/etc/passwd').read())"#],
            vec![r#"open("/etc/passwd")"#],
            vec![r#"open('/etc/passwd')"#],
            vec![r#"open("/etc/g")"#],
            vec!["cat", "/script/gi"],
            vec!["-e", r#"open("/script/gi")"#],
            vec!["type", "../outside"],
            vec!["type", "../outside/ci-notes.txt"],
            vec![r"\\127.0.0.1\share\ci-notes.txt"],
            vec!["//127.0.0.1/share/ci-notes.txt"],
            vec!["/etc/passwd"],
            vec!["/c/Users/someone/secret.txt"],
        ] {
            assert!(outside(&args).is_some(), "{args:?} must stay refused");
        }

        let sub_cwd = vec!["type".to_string(), "../inside.txt".to_string()];
        assert_eq!(outside_name(WORKSPACE, "D:/work/ws/sub", &sub_cwd), None);
        let climb = vec!["type".to_string(), "../../outside/x".to_string()];
        assert!(outside_name(WORKSPACE, "D:/work/ws/sub", &climb).is_some());
        assert!(allowed(&[r#"open('D:/work/ws/Program Files/tool.exe')"#]));
    }

    #[test]
    fn escaped_slash_regex_literal_and_replacement_are_not_paths() {
        assert!(allowed(&[
            "-e",
            r#"js.replace(/<\/script/gi, '<\\/script')"#
        ]));
        assert!(allowed(&[
            "-e",
            r#"js = js.replace(/<\/script/gi, '<\\/script');"#
        ]));
        assert!(allowed(&[
            "-e",
            r#"if (/<\/script/gi.test(html)) { return }"#
        ]));
        assert!(allowed(&[
            "-e",
            r#"if (a<b && /<\/script/gi.test(s)) { return }"#
        ]));
        assert!(allowed(&["-e", r#"const re = /["']+/g;"#]));
    }

    #[test]
    fn js_regex_prefix_context_boundaries_and_char_classes() {
        for args in [
            vec!["-e", r#"const re = /[/'"]+/g;"#],
            vec!["-e", r#"const re = /[/]+/gi;"#],
            vec!["-e", r#"let x = a / b; let y = 10 / 2 / 5;"#],
            vec!["-e", r#"x = 1; // comment with a / path ratio 1/2"#],
            vec!["-e", r#"let a = 1; /* comment */ x = 2;"#],
            vec!["-e", r#"s.replace(/["/]/g, '-')"#],
        ] {
            let landing = outside(&args);
            assert!(landing.is_none(), "{args:?} must stay allowed: {landing:?}");
        }
        for args in [
            vec!["cat", "/script/gi"],
            vec![r#"open("/script/gi")"#],
            vec![r#"open('/etc/g')"#],
            vec![r#"open("/etc/g")"#],
            vec!["-e", r#"return /foo/gi"#],
            vec!["-e", "const r = /abc\n/etc/passwd"],
            vec!["-e", r#"x = 1; // /etc/passwd"#],
            vec!["-e", r#"const r = /abc/gin/etc/passwd"#],
            // Conservative regex skip: `/a/b/c` after `\/` normalization is a
            // multi-segment absolute-looking path, so it is not exempted.
            vec!["-e", r#"const r = /a\/b\/c/g;"#],
        ] {
            assert!(outside(&args).is_some(), "{args:?} must stay refused");
        }
    }

    #[test]
    fn unc_like_and_malformed_locations_fail_closed() {
        for spelling in [
            "///etc/passwd",
            "//server",
            r"\\server",
            "//127.0.0.1/",
            r"\\127.0.0.1\",
            r"\\server\",
            r"\\\server",
            r"\\server\share",
            "//127.0.0.1/share",
            "/../outside",
            "D:/../outside",
            r"\..\outside",
        ] {
            assert!(
                outside(&[spelling]).is_some(),
                "{spelling} must fail closed, never be allowed"
            );
        }
        assert!(allowed(&[r"const x = 1; //comment"]));
        assert!(allowed(&[r"int a = 4 // 2"]));
        assert_eq!(
            outside_name(WORKSPACE, "D:/work/ws/sub", &["../inside".to_string()]),
            None
        );
        assert!(
            outside_name(WORKSPACE, "D:/work/ws/sub", &["../../outside".to_string()]).is_some()
        );
    }

    #[test]
    fn regex_class_and_replacement_escapes_are_not_locations() {
        for args in [
            vec![r"print(r'\d')"],
            vec![r"print(r'\s')"],
            vec![r"print(r'\w')"],
            vec![r"print(r'\D')"],
            vec![r"print(r'\S')"],
            vec![r"print(r'\W')"],
            vec![r"print('\d')"],
            vec![r"s.replace(/a/g, '\\n')"],
            vec![r"s.replace(/a/g, '\\t')"],
            vec![r"\d"],
            vec![r"\s"],
            vec![r"\w"],
            vec![r"\u4e2d\u6587"],
            vec![r"\x0a"],
            vec![r"\n"],
            vec![r"print('\u4e2d\u6587')"],
            vec![r"print('\x0a')"],
            vec![r"print('\n')"],
        ] {
            let landing = outside(&args);
            assert!(landing.is_none(), "{args:?} is escape text: {landing:?}");
        }
    }

    #[test]
    fn backslash_root_and_unc_paths_stay_refused_after_escape_handling() {
        for args in [
            vec![r"\Windows\System32"],
            vec![r"\Windows\System32\drivers"],
            vec![r"\Users\someone\file.txt"],
            vec![r#"open('\Windows\System32')"#],
            vec![r"\\127.0.0.1\share\ci-notes.txt"],
            vec![r#"open('\\server\share')"#],
        ] {
            assert!(outside(&args).is_some(), "{args:?} must stay refused");
        }
    }

    #[test]
    fn real_unc_shares_and_dot_dot_climbs_stay_refused() {
        for spelling in [
            r"\\server\share",
            r"\\127.0.0.1\share",
            "//127.0.0.1/share",
            r"\\server\share\dir\file.txt",
            "/../outside",
            "D:/../outside",
            r"\..\outside",
        ] {
            assert!(
                outside(&[spelling]).is_some(),
                "{spelling} must remain refused"
            );
        }
        let climb: Vec<String> = ["type", "../../outside"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        assert!(outside_name(WORKSPACE, "D:/work/ws/sub", &climb).is_some());
    }

    #[test]
    fn string_literal_doubled_backslash_unc_and_root_paths_are_refused() {
        for body in [
            r#"require('fs').readFileSync('\\\\server\\share\\secret.txt')"#,
            r#"open("\\\\server\\share\\secret.txt")"#,
            r#"open('\\Windows\\System32\\drivers\\etc\\hosts')"#,
        ] {
            assert!(
                outside(&[body]).is_some(),
                "inline literal must be refused: {body}"
            );
        }
        for run in [
            r"\\\\server\\share\\secret.txt",
            r"\\Windows\\System32\\drivers\\etc\\hosts",
        ] {
            let bare = outside(&[run]);
            assert!(bare.is_some(), "bare run must be refused: {run}");
            let inline_args = [format!("type {run}")];
            let inline = outside_name(WORKSPACE, WORKSPACE, &inline_args);
            assert_eq!(
                bare.is_some(),
                inline.is_some(),
                "bare vs inline verdict mismatch for {run}"
            );
            assert!(
                inline.is_some(),
                "inline unquoted run must be refused: {run}"
            );
        }
        assert!(allowed(&[r#"'<\\/script'"#]));
        assert!(allowed(&[
            "-e",
            r#"js.replace(/<\/script/gi, '<\\/script')"#,
        ]));
    }

    #[test]
    fn js_regex_method_suffix_boundary_is_not_prefix_matched() {
        for args in [
            vec!["dd", "if=/etc/.test-vectors/secret.txt"],
            vec!["dd", "if=/etc/.exec-cache/secret.txt"],
            vec!["dd", "if=/etc/.test/secret.txt"],
            vec!["dd", "if=/etc/.exec/secret.txt"],
        ] {
            assert!(outside(&args).is_some(), "{args:?} must stay refused");
        }
        for args in [
            vec!["-e", r"/abc/g.test(s)"],
            vec!["-e", r"/abc/g.exec(s)"],
            vec!["-e", r"/npm-cache/i.test(p)"],
        ] {
            assert!(
                allowed(&args),
                "{args:?} is a JS method call and stays allowed"
            );
        }
    }

    #[test]
    fn regex_body_conservative_path_check_blocks_bash_escaped_paths() {
        for args in [
            vec!["bash", "-c", r"dd if=/etc\/passwd status=none # /"],
            vec!["bash", "-c", r"dd if=\/etc\/passwd status=none # /"],
            vec!["bash", "-c", r"dd if=/tmp\/a:b\/file status=none # /"],
            vec![
                "bash",
                "-c",
                r"dd if=/tmp\/2026-12-25T10:00:00\/secret.txt status=none # /",
            ],
            vec!["bash", "-c", r"dd if=/etc\/a:b\/shadow status=none # /"],
        ] {
            assert!(outside(&args).is_some(), "{args:?} must stay refused");
        }
    }

    #[test]
    fn spaced_prose_quoted_strings_fall_back_to_runs() {
        for args in [
            vec![r#"s.replace(/a/g, '/see / also')"#],
            vec![r#"print('/note / done')"#],
            vec![r#"log('// see / docs')"#],
        ] {
            let landing = outside(&args);
            assert!(
                landing.is_none(),
                "{args:?} is prose text, not one path: {landing:?}"
            );
        }
        for spelling in ["/etc/secret file.txt", "/tmp/secret file.txt"] {
            let l = outside(&[spelling]).expect("outside spaced POSIX path refused");
            assert_eq!(l.token, spelling);
        }
        let inline = outside(&[r#"open('/etc/secret file.txt')"#]).expect("inline refused");
        assert_eq!(inline.token, "/etc/secret file.txt");
        for body in [
            r#"open('/Program Files/secret.txt')"#,
            r#"open('/opt my dir/secret.txt')"#,
        ] {
            let landing = outside(&[body]).expect("first directory contains spaces");
            assert!(
                landing.location.contains("secret.txt"),
                "the whole outside path must be judged: {body} -> {landing:?}"
            );
        }
        let python = outside(&["python", "-c", r"open('/Program Files/secret.txt').read()"]);
        assert!(python.is_some(), "inline Python call must stay refused");
    }

    #[test]
    fn root_relative_windows_path_with_segments_is_refused() {
        for spelling in [r"\Windows\System32", r"\Windows\System32\drivers"] {
            assert!(
                outside(&[spelling]).is_some(),
                "{spelling} names an outside root-relative directory"
            );
        }
    }

    #[test]
    fn a_call_with_nothing_to_run_has_nothing_to_judge() {
        assert!(allowed(&[]));
        assert!(allowed(&[""]));
    }

    #[test]
    fn outside_browser_binary_refusal_guides_to_program_and_playwright_channel() {
        let args = vec![
            "-e".to_string(),
            "const {chromium}=require('playwright'); chromium.launch({executablePath: 'C:/Users/me/AppData/Local/ms-playwright/chromium-1148/chrome-win/chrome.exe'})".to_string(),
        ];
        let error = refuse_outside_names(WORKSPACE, WORKSPACE, &args).expect_err("outside refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("outside the workspace"),
            "{}",
            error.message
        );
        assert!(error.message.contains(WORKSPACE), "{}", error.message);
        assert!(error.message.contains("fs.read"), "{}", error.message);

        assert!(
            error.message.contains("program"),
            "refusal must tell model installed binaries belong in the program field: {}",
            error.message
        );
        assert!(
            error.message.contains("channel") && error.message.contains("chrome"),
            "refusal must name Playwright system browser channels as the browser path: {}",
            error.message
        );
        assert!(
            !error
                .message
                .contains("bring the file into the workspace first"),
            "generic bring-into-workspace advice pushed model to download a browser into .browsers: {}",
            error.message
        );

        let explicit_arg = vec![
            "C:/Program Files/Google/Chrome/Application/chrome.exe".to_string(),
            "--headless".to_string(),
        ];
        assert!(
            refuse_outside_names(WORKSPACE, WORKSPACE, &explicit_arg).is_err(),
            "an outside browser path in args stays refused"
        );
    }
}
