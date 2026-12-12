//! The artifacts checker: what `pet-harness verify-artifacts` does, as a library.
//!
//! This is deliberately the whole of the subcommand's behaviour, and it is deliberately
//! free of the store, the provider, the tool registry and the loop. The command exists
//! to be run *by the verifier*, in its own process, while the harness that started it
//! still holds the store's single-writer lease: anything here that opened the store
//! would make every artifacts verification fail on a lease it should never have asked
//! for. `verify-artifacts` therefore parses its manifest, reads the files, and prints a
//! [`ArtifactReport`] — no `HarnessConfig`, no `Store::open`, no recovery.
//!
//! What a pass means is narrow on purpose (see [`ARTIFACT_SCOPE_NOTE`]): the file is
//! still where the turn wrote it, its bytes are the bytes the turn left, and — for the
//! formats this build can open — the package parses and its body is not empty. Nothing
//! here evaluates whether the document *says* the right thing; that needs a verifier
//! with a criterion, which is what `mode: "command"` is for.

use std::path::Path;

use pet_kernel::artifacts::{
    ArtifactCheck, ArtifactEntry, ArtifactKind, ArtifactManifest, ArtifactReport, ArtifactStatus,
    ARTIFACT_SCOPE_NOTE, ARTIFACT_WIRE_VERSION,
};
use pet_kernel::canonical::sha256_digest;

/// The version written into every report: the identity of the binary that checked, which
/// is not necessarily the version of the process that spawned it.
pub const CHECKER_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Exit codes `verify-artifacts` returns. `main` maps them straight out.
pub const EXIT_PASS: i32 = 0;
pub const EXIT_FAILED: i32 = 1;
pub const EXIT_UNUSABLE: i32 = 2;

/// Checks every entry of one manifest. The caller decides what to do with `ok`.
pub fn check_manifest(manifest: &ArtifactManifest) -> ArtifactReport {
    let checks: Vec<ArtifactCheck> = manifest.entries.iter().map(check_entry).collect();
    let failures = checks
        .iter()
        .filter(|check| !check.status.is_pass())
        .count();
    // An empty manifest is never a pass: a turn that wrote nothing has nothing to show,
    // and this is the one place that fact is turned into a verdict.
    let ok = !checks.is_empty() && failures == 0;
    ArtifactReport {
        version: ARTIFACT_WIRE_VERSION.to_string(),
        ok,
        checker_version: CHECKER_VERSION.to_string(),
        scope: ARTIFACT_SCOPE_NOTE.to_string(),
        checked: checks.len(),
        failures,
        checks,
    }
}

fn check_entry(entry: &ArtifactEntry) -> ArtifactCheck {
    let kind = entry.kind();
    let expected = entry.digest.clone();
    let mut check = ArtifactCheck {
        path: entry.path.clone(),
        kind,
        status: ArtifactStatus::Ok,
        expected_digest: expected.clone(),
        observed_digest: None,
        bytes: None,
        detail: String::new(),
    };
    let path = Path::new(&entry.path);
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) => {
            check.status = if error.kind() == std::io::ErrorKind::NotFound {
                ArtifactStatus::Missing
            } else {
                ArtifactStatus::Unreadable
            };
            check.detail = match check.status {
                ArtifactStatus::Missing => format!(
                    "this turn wrote {} but nothing is there now ({error})",
                    entry.path
                ),
                _ => format!("{} could not be read: {error}", entry.path),
            };
            return check;
        }
    };
    let observed = sha256_digest(&bytes);
    check.bytes = Some(bytes.len() as u64);
    check.observed_digest = Some(observed.clone());

    let Some(expected) = expected else {
        // The turn's own read-back failed, so there is no expectation. Treating that as
        // a pass would verify "something is there", which is not what the turn claimed.
        check.status = ArtifactStatus::DigestUnknown;
        check.detail = format!(
            "{} holds {} byte(s) ({observed}), but the turn could not read it back after \
             writing it, so there is no digest to compare against",
            entry.path,
            bytes.len()
        );
        return check;
    };
    if observed != expected {
        check.status = ArtifactStatus::DigestChanged;
        check.detail = format!(
            "{} was {} after the write and is {observed} now ({} byte(s)): the file changed \
             after the turn left it",
            entry.path,
            expected,
            bytes.len()
        );
        return check;
    }

    match kind {
        ArtifactKind::Other => {
            check.detail = format!(
                "{} is {observed} ({} byte(s)); digest matched — digest only, no format check \
                 was made for this file type",
                entry.path,
                bytes.len()
            );
        }
        ArtifactKind::Text => match std::str::from_utf8(&bytes) {
            Err(error) => {
                check.status = ArtifactStatus::NotText;
                check.detail = format!(
                    "{} is {observed} but is not valid UTF-8 text: {error}",
                    entry.path
                );
            }
            Ok(text) if text.trim().is_empty() => {
                check.status = ArtifactStatus::EmptyText;
                check.detail = format!(
                    "{} is {observed} and holds {} byte(s) of whitespace only: the file is \
                     there, but there is no text in it",
                    entry.path,
                    bytes.len()
                );
            }
            Ok(text) => {
                check.detail = format!(
                    "{} is {observed}; {} character(s) of UTF-8 text, non-empty",
                    entry.path,
                    text.chars().count()
                );
            }
        },
        ArtifactKind::Docx => match pet_tools::docx_body_text(&bytes) {
            Err(error) => {
                check.status = ArtifactStatus::Unparsable;
                check.detail = format!(
                    "{} is {observed} but does not read as a Word document: {error}",
                    entry.path
                );
            }
            Ok(text) if text.trim().is_empty() => {
                check.status = ArtifactStatus::EmptyBody;
                check.detail = format!(
                    "{} is {observed} and opens as a package, but its document body holds no \
                     text",
                    entry.path
                );
            }
            Ok(text) => match pet_tools::docx_images(&bytes) {
                // A picture whose relationship or media part is missing is a package Word
                // offers to repair. Reporting it as "a docx with text in it" would let a
                // turn pass with a figure the file cannot produce.
                Err(error) => {
                    check.status = ArtifactStatus::BrokenImageReference;
                    check.detail = format!(
                        "{} is {observed} but its pictures do not resolve: {error}",
                        entry.path
                    );
                }
                Ok(images) => {
                    check.detail = format!(
                        "{} is {observed}; the package opens, its body holds {} character(s) of \
                         text, and {}",
                        entry.path,
                        text.trim().chars().count(),
                        describe_images(&images)
                    );
                }
            },
        },
    }
    check
}

/// One clause about the pictures the package embeds, for a check's detail line: what was
/// established, in the terms the caller can act on.
fn describe_images(images: &pet_tools::DocxImages) -> String {
    if images.references == 0 {
        return "it embeds no picture".to_string();
    }
    if images.media_parts.len() == images.references {
        return format!(
            "its {} picture(s) each resolve to a media part in the package ({})",
            images.references,
            images.media_parts.join(", ")
        );
    }
    format!(
        "{} of its {} picture reference(s) resolve to a media part in the package ({}); the rest \
         are links to somewhere else",
        images.media_parts.len(),
        images.references,
        images.media_parts.join(", ")
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(label: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-artifacts-check-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("scratch");
        dir
    }

    fn display(path: &Path) -> String {
        pet_kernel::paths::display_path(path)
    }

    fn manifest(path: &Path, content: &[u8]) -> ArtifactManifest {
        ArtifactManifest::new(
            "turn:t1",
            vec![ArtifactEntry::new(
                display(path),
                Some(sha256_digest(content)),
            )],
        )
    }

    #[test]
    fn a_text_artifact_that_matches_its_digest_passes() {
        let dir = scratch("text-ok");
        let file = dir.join("report.txt");
        let content = "第一章 绪论\n";
        std::fs::write(&file, content).expect("write");
        let report = check_manifest(&manifest(&file, content.as_bytes()));
        assert!(report.ok, "{report:?}");
        assert_eq!(report.checks[0].status, ArtifactStatus::Ok);
        assert_eq!(report.checks[0].kind, ArtifactKind::Text);
        assert_eq!(report.scope, ARTIFACT_SCOPE_NOTE);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_text_artifact_of_whitespace_only_is_not_a_pass() {
        let dir = scratch("text-empty");
        let file = dir.join("report.txt");
        let content = "  \n\t\n";
        std::fs::write(&file, content).expect("write");
        let report = check_manifest(&manifest(&file, content.as_bytes()));
        assert!(!report.ok);
        assert_eq!(report.checks[0].status, ArtifactStatus::EmptyText);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_binary_artifact_is_checked_for_its_digest_and_nothing_more() {
        let dir = scratch("binary");
        let file = dir.join("figure.pdf");
        let content = [0u8, 159, 146, 150, 0, 1];
        std::fs::write(&file, content).expect("write");
        let report = check_manifest(&manifest(&file, &content));
        assert!(report.ok, "{report:?}");
        assert_eq!(report.checks[0].kind, ArtifactKind::Other);
        assert!(
            report.checks[0].detail.contains("digest only"),
            "{}",
            report.checks[0].detail
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn an_empty_manifest_is_never_a_pass() {
        let report = check_manifest(&ArtifactManifest::new("turn:t1", Vec::new()));
        assert!(!report.ok);
        assert_eq!(report.checked, 0);
        assert_eq!(report.failures, 0);
    }

    #[test]
    fn a_missing_artifact_is_not_a_pass() {
        let dir = scratch("missing");
        let file = dir.join("report.txt");
        let manifest = manifest(&file, b"whatever");
        let report = check_manifest(&manifest);
        assert!(!report.ok);
        assert_eq!(report.checks[0].status, ArtifactStatus::Missing);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_changed_artifact_names_both_digests() {
        let dir = scratch("changed");
        let file = dir.join("report.txt");
        let expected = b"the first draft";
        std::fs::write(&file, b"a later edit").expect("write");
        let report = check_manifest(&manifest(&file, expected));
        assert!(!report.ok);
        let check = &report.checks[0];
        assert_eq!(check.status, ArtifactStatus::DigestChanged);
        assert!(check.detail.contains(&sha256_digest(expected)));
        assert!(check.detail.contains(&sha256_digest(b"a later edit")));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
