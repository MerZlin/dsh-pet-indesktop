//! Path text helpers shared by tools and tests.
//!
//! `std::fs::canonicalize` on Windows returns a *verbatim* path (`\\?\C:\...`,
//! `\\?\UNC\server\share\...`). Feeding that form back to `Command::new`, to the
//! permission normalizer or to a record field produces a string that looks like a
//! UNC share named `?` and behaves differently when spawned. Every path this
//! workspace records or re-uses therefore goes through [`display_path`], which
//! strips the verbatim prefix and uses forward slashes.

use std::path::{Path, PathBuf};

pub fn strip_verbatim(text: &str) -> String {
    if let Some(rest) = text.strip_prefix("\\\\?\\UNC\\") {
        return format!("//{}", rest.replace('\\', "/"));
    }
    if let Some(rest) = text.strip_prefix("\\\\?\\") {
        return rest.replace('\\', "/");
    }
    text.replace('\\', "/")
}

/// Canonical form of an absolute path as text, with the Windows verbatim prefix
/// removed and separators normalized.
pub fn display_path(path: &Path) -> String {
    match path.canonicalize() {
        Ok(canonical) => strip_verbatim(&canonical.display().to_string()),
        Err(_) => strip_verbatim(&path.display().to_string()),
    }
}

/// The path a tool should report: absolute, prefix-free, forward slashes.
pub fn absolute_display(path: &Path) -> Option<String> {
    let text = display_path(path);
    if text.starts_with('/') || is_drive_path(&text) {
        Some(text)
    } else {
        None
    }
}

pub fn is_drive_path(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' && bytes[2] == b'/'
}

/// The stable, logical workspace an isolated child owns, derived from the physical directory a
/// run generation works in.
///
/// Every run generation of an isolated child keeps its tree in a `workspace-g<N>` sibling (see
/// `pet-harness`'s `workspace_for_generation`) so a stale admission cannot write into, or delete,
/// a newer generation's copy. That suffix is an **isolation detail, not part of the workspace's
/// identity**: the prompt names the logical `workspace`, so a resumed child books the same cache
/// epoch its first run was booked under instead of opening a new domain for a directory rename.
///
/// Only a trailing path segment that is exactly `workspace-g<digits>` is rewritten; every other
/// path is returned unchanged, so a parent's own workspace — and a directory that merely ends in
/// `-g` — is never touched.
pub fn logical_workspace_root(text: &str) -> String {
    let (head, segment) = match text.rfind(['/', '\\']) {
        Some(at) => text.split_at(at + 1),
        None => ("", text),
    };
    let Some(rest) = segment.strip_prefix("workspace-g") else {
        return text.to_string();
    };
    if rest.is_empty() || !rest.chars().all(|c| c.is_ascii_digit()) {
        return text.to_string();
    }
    format!("{head}workspace")
}

pub fn to_path(text: &str) -> PathBuf {
    PathBuf::from(text)
}

/// Turns a recorded (forward-slash) path back into the form the OS spawns with.
/// Windows process creation does not accept `/` separators in every context, so
/// the record keeps `/` and the spawn call converts.
pub fn native_path(text: &str) -> String {
    if cfg!(windows) {
        text.replace('/', "\\")
    } else {
        text.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verbatim_drive_paths_lose_the_prefix() {
        assert_eq!(
            strip_verbatim("\\\\?\\C:\\Windows\\System32\\cmd.exe"),
            "C:/Windows/System32/cmd.exe"
        );
    }

    #[test]
    fn verbatim_unc_paths_keep_their_share() {
        assert_eq!(
            strip_verbatim("\\\\?\\UNC\\server\\share\\a.txt"),
            "//server/share/a.txt"
        );
    }

    #[test]
    fn plain_paths_only_get_their_separators_normalized() {
        assert_eq!(strip_verbatim("C:\\work\\a.txt"), "C:/work/a.txt");
        assert_eq!(strip_verbatim("/tmp/a.txt"), "/tmp/a.txt");
    }

    #[test]
    fn native_paths_round_trip_for_spawning() {
        let native = native_path("C:/Windows/System32/cmd.exe");
        if cfg!(windows) {
            assert_eq!(native, r"C:\Windows\System32\cmd.exe");
        } else {
            assert_eq!(native, "C:/Windows/System32/cmd.exe");
        }
    }

    #[test]
    fn a_canonicalized_temp_path_is_absolute_and_prefix_free() {
        let dir = std::env::temp_dir();
        let text = display_path(&dir);
        assert!(!text.contains("\\\\?\\"), "{text}");
        assert!(!text.contains('\\'), "{text}");
    }
}

/// Resolves a tool path argument against a workspace root.
///
/// Why this exists: a tool path used to have to be absolute, and a real model answering a
/// coding task sent `.`, `run_tests.py`, `docs/FORMAT.md` — 14 refusals in ten rounds
/// (`evidence/45/d1-coding/FINDING-relative-paths.md`). A model's "current directory" is
/// the workspace; refusing that is not a guard, it is a dead end.
///
/// Resolution is lexical on purpose: the result is text, not an inode, so no directory has
/// to exist yet for a write. A `..` that would climb above the anchor is an error **here**,
/// which is what keeps an out-of-scope relative path from ever reaching the permission
/// layer (the original `contracts/permission.md` P37 requirement).
pub fn resolve_against_workspace(root: &str, raw: &str) -> Result<String, String> {
    let folded = strip_verbatim(raw);
    let text = folded.trim();
    if text.is_empty() {
        return Err("the path is empty".to_string());
    }
    if text.starts_with('/') || is_drive_path(text) {
        return fold_dot_segments(text);
    }
    // The floor is the workspace itself: a `..` may walk up to the root but not past it.
    let root_text = strip_verbatim(root);
    let (anchor, root_rest) = split_anchor(root_text.trim().trim_end_matches('/'))?;
    let mut parts: Vec<&str> = root_rest
        .split('/')
        .filter(|segment| !segment.is_empty() && *segment != ".")
        .collect();
    let floor = parts.len();
    for segment in text.split('/') {
        match segment {
            "" | "." => continue,
            ".." => {
                if parts.len() <= floor {
                    return Err("the path climbs out of the workspace with `..`".to_string());
                }
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        Ok(anchor)
    } else {
        Ok(format!("{anchor}{}", parts.join("/")))
    }
}

/// Splits an absolute path into (anchor, remainder); the anchor keeps its separator.
fn split_anchor(text: &str) -> Result<(String, &str), String> {
    if let Some(rest) = text.strip_prefix("//") {
        let mut pieces = rest.splitn(3, '/');
        let server = pieces.next().unwrap_or("");
        let share = pieces.next().unwrap_or("");
        let tail = pieces.next().unwrap_or("");
        if server.is_empty() || share.is_empty() {
            return Err("the path is not a usable UNC path".to_string());
        }
        return Ok((format!("//{server}/{share}/"), tail));
    }
    if is_drive_path(text) {
        return Ok((text[..3].to_string(), &text[3..]));
    }
    if let Some(tail) = text.strip_prefix('/') {
        return Ok(("/".to_string(), tail));
    }
    Err("the path is not absolute and has no workspace to resolve against".to_string())
}

/// Folds `.` and `..` lexically. Popping past the anchor is a climb out of the root.
fn fold_dot_segments(text: &str) -> Result<String, String> {
    let (anchor, rest) = split_anchor(text)?;
    let mut parts: Vec<&str> = Vec::new();
    for segment in rest.split('/') {
        match segment {
            "" | "." => continue,
            ".." => {
                if parts.pop().is_none() {
                    return Err("the path climbs out of the workspace with `..`".to_string());
                }
            }
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        Ok(anchor)
    } else {
        Ok(format!("{anchor}{}", parts.join("/")))
    }
}

#[cfg(test)]
mod resolve_tests {
    use super::*;

    #[test]
    fn a_relative_path_lands_under_the_root() {
        assert_eq!(
            resolve_against_workspace("D:/work/ws", "note.txt").unwrap(),
            "D:/work/ws/note.txt"
        );
        assert_eq!(
            resolve_against_workspace("D:/work/ws/", "./sub/note.txt").unwrap(),
            "D:/work/ws/sub/note.txt"
        );
        assert_eq!(
            resolve_against_workspace("D:/work/ws", "sub/../note.txt").unwrap(),
            "D:/work/ws/note.txt"
        );
    }

    #[test]
    fn a_climb_is_refused_before_it_can_reach_the_permission_layer() {
        for bad in ["../note.txt", "sub/../../note.txt", "./../x"] {
            let error =
                resolve_against_workspace("D:/work/ws", bad).expect_err("a climb must be refused");
            assert!(error.contains("climbs out"), "{bad}: {error}");
        }
    }

    #[test]
    fn an_absolute_path_is_folded_but_never_rebased() {
        assert_eq!(
            resolve_against_workspace("D:/work/ws", "C:/other/a.txt").unwrap(),
            "C:/other/a.txt"
        );
        assert_eq!(
            resolve_against_workspace("D:/work/ws", "C:/other/../a.txt").unwrap(),
            "C:/a.txt"
        );
        assert!(resolve_against_workspace("D:/work/ws", "C:/../a.txt").is_err());
    }
}
