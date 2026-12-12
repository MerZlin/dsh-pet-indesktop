//! A wrapped string literal must not bake the source's indentation into its text.
//!
//! The defect this pins is mechanical and repeated: a message written across several
//! source lines, then "fixed" by deleting the `\` continuations without joining the
//! pieces. Rust keeps the whitespace, so the bytes that reach the user (and the model)
//! contain a run of spaces where a single space belongs:
//!
//! ```text
//! "the prompt did not fit the model's context window after {} bounded compaction              attempt(s): …"
//! ```
//!
//! Every one of those strings is *displayed*: a reason code's detail in the turn record,
//! a fact in the wire body a model reads, an error a person reads in a terminal. A run of
//! 14 spaces in the middle of a sentence is the visible result.
//!
//! The detector is deliberately narrow so it does not become a style police: eight or
//! more consecutive spaces **inside one string literal**, with a non-space character on
//! both sides. Deliberate alignment (two or four spaces, tables, indented bullets) is
//! untouched, and so is indentation outside a literal. The threshold is eight because
//! the smallest run this defect produced in this tree was eight.

use std::path::{Path, PathBuf};

/// One finding: where, and the offending text.
#[derive(Debug)]
struct Finding {
    path: String,
    line: usize,
    text: String,
}

/// The smallest run of spaces the defect produces. Sources indent by four, so a
/// continuation of a wrapped string inside a nested block leaves at least eight.
const DEFECT_SPACES: usize = 8;

/// Every run of `DEFECT_SPACES` or more spaces that sits inside a single string literal,
/// with a non-space character on both sides of it.
fn runs_in_strings(line: &str) -> Vec<(usize, usize)> {
    let bytes: Vec<char> = line.chars().collect();
    let mut runs = Vec::new();
    // Walk the line tracking whether we are inside a `"…"` literal. A `\` inside one
    // escapes the next character, which matters for `\"` and for the newline escapes
    // these strings are made of.
    let mut inside = false;
    let mut escaped = false;
    let mut run_start: Option<usize> = None;
    for (index, character) in bytes.iter().enumerate() {
        let character = *character;
        if escaped {
            escaped = false;
            if inside && run_start.is_some() && character != ' ' {
                run_start = None;
            }
            continue;
        }
        match character {
            '\\' if inside => {
                escaped = true;
                run_start = None;
            }
            '"' => {
                inside = !inside;
                run_start = None;
            }
            ' ' if inside => {
                if run_start.is_none() {
                    run_start = Some(index);
                }
            }
            _ => {
                if let Some(start) = run_start.take() {
                    // A run only counts when something that is not a space precedes it:
                    // leading spaces after the opening quote are not this defect.
                    if index - start >= DEFECT_SPACES && start > 0 {
                        let before = bytes.get(start.wrapping_sub(1)).copied().unwrap_or(' ');
                        if before != ' ' && before != '"' {
                            runs.push((start, index));
                        }
                    }
                }
            }
        }
    }
    runs
}

/// The same rule applied to a whole file's text, one line at a time.
fn findings_in(path: &Path, source: &str) -> Vec<Finding> {
    let mut found = Vec::new();
    for (index, line) in source.lines().enumerate() {
        if runs_in_strings(line).is_empty() {
            continue;
        }
        found.push(Finding {
            path: path.display().to_string(),
            line: index + 1,
            text: line.trim().to_string(),
        });
    }
    found
}

fn rust_files(root: &Path, into: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            rust_files(&path, into);
        } else if path.extension().is_some_and(|extension| extension == "rs") {
            into.push(path);
        }
    }
}

/// The detector is only a guard while it still detects. These two samples are the
/// defect and its fixed form, verbatim from this tree — if the detector stops seeing the
/// first, every other assertion in this file becomes a no-op that reports "clean".
#[test]
fn the_detector_still_sees_the_defect_it_exists_for() {
    let bad = concat!(
        "                \"the prompt did not fit the model's context window after {} bounded ",
        "compaction              attempt(s): {} request(s) were spent.\","
    );
    assert_eq!(
        runs_in_strings(bad).len(),
        1,
        "the detector no longer flags a wrapped literal: {bad}"
    );
    // Seven spaces are alignment, not this defect; leading indentation inside a literal
    // is the author's own choice; and a run outside the quotes is source formatting.
    for good in [
        "        \"a b c d e f      g\",",
        "        \"   indented sentence\",",
        "        let x = 1;              // aligned comment",
    ] {
        assert!(
            runs_in_strings(good).is_empty(),
            "the detector flags a line that is not this defect: {good}"
        );
    }
}

/// No string literal in the harness's own sources carries a continuation indent.
///
/// The scan covers `crates/*/src`, not `crates/*/tests`: the defect is about text the
/// harness *emits* — a reason detail in the turn record, a fact in the wire body a model
/// reads, an error a person reads — and a test's assertion message is a developer-facing
/// diagnostic on a different surface. (Four such literals exist under `crates/*/tests`
/// today; they are recorded in `evidence/45/H0-FIX-W3B-2026-11-15.md` rather than
/// rewritten, because one of those files belongs to a lane that was editing it during
/// this sweep.)
#[test]
fn no_string_literal_carries_a_continuation_indent() {
    let crate_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let root = crate_dir
        .parent()
        .and_then(|path| path.parent())
        .expect("crates/<crate>")
        .to_path_buf();
    let mut files = Vec::new();
    let Ok(crates) = std::fs::read_dir(root.join("crates")) else {
        panic!("cannot read {}/crates", root.display());
    };
    for entry in crates.flatten() {
        rust_files(&entry.path().join("src"), &mut files);
    }
    assert!(
        files.len() > 20,
        "the scan found {} Rust sources under {} — a guard that scans nothing always passes",
        files.len(),
        root.display()
    );
    let mut found = Vec::new();
    for path in &files {
        let Ok(source) = std::fs::read_to_string(path) else {
            continue;
        };
        let relative = path.strip_prefix(&root).unwrap_or(path);
        found.extend(findings_in(relative, &source));
    }
    if found.is_empty() {
        return;
    }
    let report: Vec<String> = found
        .iter()
        .map(|finding| format!("{}:{}: {}", finding.path, finding.line, finding.text))
        .collect();
    panic!(
        "{} string literal(s) keep their source indentation in the text they emit. Join each \
         one with a single space (or use `\\` continuations, which strip both the newline \
         and the next line's indent):\n{}",
        found.len(),
        report.join("\n")
    );
}
