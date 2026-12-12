//! `verify-artifacts`: the store-free checker `verifySpec {mode: "artifacts"}` runs.
//!
//! These tests drive the real binary, because the checker's whole point is that it is a
//! *separate process* reading the filesystem on its own. Everything here is the contract
//! the artifacts verifier depends on: a pass means every file the turn left is still
//! there, byte-identical, and — for the formats this build can open — readable with a
//! non-empty body; anything else is a failure with a reason the model can act on.
//!
//! The last test is the one that keeps the whole mode usable: the checker must not open
//! the store. The harness that spawns it holds the single-writer lease for the whole
//! turn, so a checker that opened the store would either fail on that lease or, worse,
//! become a second writer on a live store.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::json;

use pet_kernel::artifacts::{
    ArtifactEntry, ArtifactManifest, ArtifactReport, ArtifactStatus, ARTIFACT_SCOPE_NOTE,
    ARTIFACT_WIRE_VERSION,
};
use pet_kernel::canonical::sha256_digest;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    // Tests in one binary run in parallel threads, so the clock alone collides: two
    // directories with the same name meant one test deleting another's manifest.
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let ordinal = COUNTER.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let root = std::env::temp_dir().join(format!(
        "pet-artifacts-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        ordinal
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// Runs the checker the way the verifier does: one child process, one manifest file.
fn check(manifest: &ArtifactManifest) -> (i32, Option<ArtifactReport>, String, String) {
    let dir = temp_root("run");
    let path = dir.join("manifest.json");
    std::fs::write(
        &path,
        serde_json::to_vec_pretty(manifest).expect("manifest serializes"),
    )
    .expect("manifest");
    let output = Command::new(binary())
        .arg("verify-artifacts")
        .arg("--manifest")
        .arg(&path)
        .output()
        .expect("the checker runs");
    let _ = std::fs::remove_dir_all(&dir);
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    (
        output.status.code().unwrap_or(-1),
        serde_json::from_slice(&output.stdout).ok(),
        stdout,
        stderr,
    )
}

fn manifest_of(entries: Vec<ArtifactEntry>) -> ArtifactManifest {
    ArtifactManifest::new("turn:t1", entries)
}

fn entry_for(path: &Path) -> ArtifactEntry {
    let bytes = std::fs::read(path).expect("read the file just written");
    ArtifactEntry::new(display(path), Some(sha256_digest(&bytes)))
}

fn report_of(stdout: &str, stderr: &str) -> ArtifactReport {
    serde_json::from_str(stdout).unwrap_or_else(|error| {
        panic!("the checker printed no report ({error}); stdout: {stdout:?} stderr: {stderr:?}")
    })
}

#[test]
fn a_file_the_turn_left_unchanged_is_confirmed() {
    let root = temp_root("pass");
    let file = root.join("report.txt");
    std::fs::write(&file, "第一章 绪论\n").expect("write");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 0, "stdout: {stdout} stderr: {stderr}");
    let report = report.expect("a report");
    assert!(report.ok, "{report:?}");
    assert_eq!(report.version, ARTIFACT_WIRE_VERSION);
    assert_eq!(report.checked, 1);
    assert_eq!(report.failures, 0);
    assert_eq!(report.checks[0].status, ArtifactStatus::Ok);
    // The record says how far the pass reaches, and the checker is where that sentence
    // comes from — one source, quoted by everything downstream.
    assert_eq!(report.scope, ARTIFACT_SCOPE_NOTE);
    assert!(report.checks[0].detail.contains("UTF-8"));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_deleted_artifact_is_not_a_pass() {
    let root = temp_root("deleted");
    let file = root.join("report.txt");
    std::fs::write(&file, "draft\n").expect("write");
    let entry = entry_for(&file);
    std::fs::remove_file(&file).expect("delete");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry]));
    assert_eq!(code, 1, "a missing artifact cannot pass: {stdout} {stderr}");
    let report = report.expect("a report");
    assert!(!report.ok);
    assert_eq!(report.failures, 1);
    assert_eq!(report.checks[0].status, ArtifactStatus::Missing);
    assert!(
        report.checks[0].detail.contains("nothing is there now"),
        "{}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_tampered_artifact_is_not_a_pass() {
    let root = temp_root("tampered");
    let file = root.join("report.txt");
    std::fs::write(&file, "the first draft\n").expect("write");
    let entry = entry_for(&file);
    let expected = entry.digest.clone().expect("expected digest");
    std::fs::write(&file, "a later edit\n").expect("edit");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry]));
    assert_eq!(code, 1, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert_eq!(report.checks[0].status, ArtifactStatus::DigestChanged);
    let detail = &report.checks[0].detail;
    assert!(detail.contains(&expected), "{detail}");
    assert!(
        detail.contains(&sha256_digest(b"a later edit\n")),
        "the finding names what it read as well as what it expected: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A `.docx` written here, so a test can decide exactly what is inside it.
fn write_docx(path: &Path, body: &str) {
    let file = std::fs::File::create(path).expect("create docx");
    let mut writer = zip::ZipWriter::new(file);
    let options = zip::write::SimpleFileOptions::default();
    writer
        .start_file("[Content_Types].xml", options)
        .expect("content types");
    writer.write_all(b"<Types/>").expect("write types");
    let document = format!(
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
         <w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">\
         <w:body>{body}</w:body></w:document>"
    );
    writer
        .start_file("word/document.xml", options)
        .expect("document part");
    writer
        .write_all(document.as_bytes())
        .expect("write document");
    writer.finish().expect("finish docx");
}

#[test]
fn a_readable_docx_with_a_body_is_confirmed_as_a_package() {
    let root = temp_root("docx-ok");
    let file = root.join("report.docx");
    write_docx(&file, "<w:p><w:r><w:t>实验报告</w:t></w:r></w:p>");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 0, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert!(report.ok, "{report:?}");
    assert_eq!(report.checks[0].kind, pet_kernel::ArtifactKind::Docx);
    assert!(
        report.checks[0]
            .detail
            .contains("body holds 4 character(s)"),
        "{}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_docx_that_is_not_a_package_is_not_a_pass() {
    let root = temp_root("docx-garbage");
    let file = root.join("report.docx");
    std::fs::write(&file, b"this was never a zip, and the digest will match").expect("write");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(
        code, 1,
        "the digest matches but the file is not a document: {stdout} {stderr}"
    );
    let report = report.expect("a report");
    assert_eq!(report.checks[0].status, ArtifactStatus::Unparsable);
    assert!(
        report.checks[0]
            .detail
            .contains("does not read as a Word document"),
        "{}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_docx_package_without_a_document_part_is_not_a_pass() {
    let root = temp_root("docx-no-part");
    let file = root.join("report.docx");
    let handle = std::fs::File::create(&file).expect("create");
    let mut writer = zip::ZipWriter::new(handle);
    let options = zip::write::SimpleFileOptions::default();
    writer
        .start_file("[Content_Types].xml", options)
        .expect("types");
    writer.write_all(b"<Types/>").expect("write");
    writer.finish().expect("finish");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 1, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert_eq!(report.checks[0].status, ArtifactStatus::Unparsable);
    assert!(
        report.checks[0].detail.contains("word/document.xml"),
        "{}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A `.docx` with a picture in it, and whatever the caller decides about the two parts
/// that make the picture real: the relationship and the media part.
fn write_docx_with_picture(
    path: &Path,
    embed_id: &str,
    relationships: Option<&str>,
    media: Option<(&str, &[u8])>,
) {
    let file = std::fs::File::create(path).expect("create docx");
    let mut writer = zip::ZipWriter::new(file);
    let options = zip::write::SimpleFileOptions::default();
    writer
        .start_file("[Content_Types].xml", options)
        .expect("content types");
    writer
        .write_all(
            b"<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">\
              <Default Extension=\"png\" ContentType=\"image/png\"/></Types>",
        )
        .expect("write types");
    let body = format!(
        "<w:p><w:r><w:t>图示：</w:t></w:r></w:p>\
         <w:p><w:r><w:drawing><wp:inline \
         xmlns:wp=\"http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing\" \
         xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" \
         xmlns:r=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships\">\
         <a:blip r:embed=\"{embed_id}\"/></wp:inline></w:drawing></w:r></w:p>"
    );
    let document = format!(
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
         <w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">\
         <w:body>{body}</w:body></w:document>"
    );
    writer
        .start_file("word/document.xml", options)
        .expect("document part");
    writer
        .write_all(document.as_bytes())
        .expect("write document");
    if let Some(relationships) = relationships {
        writer
            .start_file("word/_rels/document.xml.rels", options)
            .expect("relationships part");
        writer
            .write_all(relationships.as_bytes())
            .expect("write relationships");
    }
    if let Some((name, bytes)) = media {
        writer.start_file(name, options).expect("media part");
        writer.write_all(bytes).expect("write media");
    }
    writer.finish().expect("finish docx");
}

fn picture_relationship(target: &str) -> String {
    format!(
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
         <Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">\
         <Relationship Id=\"rId9\" \
         Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/image\" \
         Target=\"{target}\"/></Relationships>"
    )
}

/// A picture the package can produce is part of what "structurally checked" means: the
/// detail line has to say the picture was resolved, or a reader cannot tell a document
/// with a figure in it from one whose figure is a broken reference.
#[test]
fn a_docx_whose_picture_resolves_to_a_media_part_is_confirmed() {
    let root = temp_root("docx-picture-ok");
    let file = root.join("report.docx");
    write_docx_with_picture(
        &file,
        "rId9",
        Some(&picture_relationship("media/figure.png")),
        Some((
            "word/media/figure.png",
            b"\x89PNG\r\n\x1a\nnot decoded here",
        )),
    );
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 0, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert!(report.ok, "{report:?}");
    let detail = &report.checks[0].detail;
    assert!(
        detail.contains("1 picture(s)") && detail.contains("word/media/figure.png"),
        "the finding has to name the picture it resolved: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_docx_whose_picture_relationship_is_missing_is_not_a_pass() {
    let root = temp_root("docx-picture-relationship");
    let file = root.join("report.docx");
    // The body embeds an id the relationships part does not declare.
    write_docx_with_picture(
        &file,
        "rId404",
        Some(&picture_relationship("media/figure.png")),
        Some(("word/media/figure.png", b"\x89PNG\r\n\x1a\nbytes")),
    );
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(
        code, 1,
        "the body embeds a picture the package cannot produce: {stdout} {stderr}"
    );
    let report = report.expect("a report");
    assert_eq!(
        report.checks[0].status,
        ArtifactStatus::BrokenImageReference
    );
    assert_eq!(
        report.checks[0].status.reason_code(),
        "artifact_image_reference_broken"
    );
    let detail = &report.checks[0].detail;
    assert!(
        detail.contains("rId404") && detail.contains("does not declare"),
        "the finding has to name the reference that does not resolve: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_docx_whose_picture_points_at_no_part_is_not_a_pass() {
    let root = temp_root("docx-picture-missing-part");
    let file = root.join("report.docx");
    write_docx_with_picture(
        &file,
        "rId9",
        Some(&picture_relationship("media/figure.png")),
        None,
    );
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 1, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert_eq!(
        report.checks[0].status,
        ArtifactStatus::BrokenImageReference
    );
    let detail = &report.checks[0].detail;
    assert!(
        detail.contains("word/media/figure.png") && detail.contains("not in the package"),
        "{detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_docx_with_no_text_in_its_body_is_not_a_pass() {
    let root = temp_root("docx-empty");
    let file = root.join("report.docx");
    write_docx(&file, "<w:p><w:r><w:t>   </w:t></w:r></w:p>");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 1, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert_eq!(report.checks[0].status, ArtifactStatus::EmptyBody);
    assert!(
        report.checks[0].detail.contains("body holds no text"),
        "{}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_empty_text_file_is_not_a_pass() {
    let root = temp_root("text-empty");
    let file = root.join("notes.md");
    std::fs::write(&file, "   \n\t\n").expect("write");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 1, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert_eq!(report.checks[0].status, ArtifactStatus::EmptyText);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_unrecognised_format_is_judged_on_its_digest_and_nothing_else() {
    let root = temp_root("binary");
    let file = root.join("figure.pdf");
    std::fs::write(&file, [0u8, 159, 146, 150, 0, 1, 2]).expect("write");
    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(code, 0, "{stdout} {stderr}");
    let report = report.expect("a report");
    assert!(report.ok);
    assert_eq!(report.checks[0].kind, pet_kernel::ArtifactKind::Other);
    assert!(
        report.checks[0].detail.contains("digest only"),
        "no quality is claimed for a format this build cannot read: {}",
        report.checks[0].detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_empty_manifest_is_never_a_pass() {
    let (code, _, stdout, stderr) = check(&manifest_of(Vec::new()));
    assert_eq!(
        code, 1,
        "a turn that wrote nothing has nothing to show: {stdout} {stderr}"
    );
    let report = report_of(&stdout, &stderr);
    assert!(!report.ok);
    assert_eq!(report.checked, 0);
    assert!(report.checks.is_empty());
}

#[test]
fn a_manifest_this_build_does_not_read_is_refused_without_a_verdict() {
    let dir = temp_root("version");
    let path = dir.join("manifest.json");
    std::fs::write(
        &path,
        json!({"version": "pet-artifacts-v0", "turnId": "turn:t1", "entries": []}).to_string(),
    )
    .expect("manifest");
    let output = Command::new(binary())
        .arg("verify-artifacts")
        .arg("--manifest")
        .arg(&path)
        .output()
        .expect("runs");
    assert_eq!(
        output.status.code(),
        Some(pet_harness::artifacts::EXIT_UNUSABLE),
        "{output:?}"
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("pet-artifacts-v0"), "{stderr}");
    assert!(
        output.stdout.is_empty(),
        "no report is printed for a manifest it cannot read: {:?}",
        String::from_utf8_lossy(&output.stdout)
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// Every file under `dir`, with its size and modification time.
fn snapshot(dir: &Path) -> Vec<(String, u64, std::time::SystemTime)> {
    let mut found = Vec::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(current) = stack.pop() {
        let Ok(entries) = std::fs::read_dir(&current) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let Ok(metadata) = entry.metadata() else {
                continue;
            };
            if metadata.is_dir() {
                stack.push(path);
                continue;
            }
            found.push((
                path.strip_prefix(dir)
                    .unwrap_or(&path)
                    .display()
                    .to_string(),
                metadata.len(),
                metadata.modified().unwrap_or(std::time::UNIX_EPOCH),
            ));
        }
    }
    found.sort();
    found
}

#[test]
fn the_checker_runs_while_the_store_lease_is_held_and_leaves_the_store_alone() {
    // The harness holds this lease for the whole turn. A checker that opened the store
    // would land here as a lease failure, and one that *did* open it would be a second
    // writer on a live store — either way this is the test that would notice.
    let root = temp_root("store");
    let store_root = root.join("store");
    let _store = pet_store::Store::open(pet_store::StoreOptions::new(
        &store_root,
        "profile:artifacts",
        "instance:artifacts",
        1,
    ))
    .expect("the harness holds the store");

    let file = root.join("report.txt");
    std::fs::write(&file, "written while the store was open\n").expect("write");
    let before = snapshot(&store_root);
    assert!(!before.is_empty(), "the store has files to protect");

    let (code, report, stdout, stderr) = check(&manifest_of(vec![entry_for(&file)]));
    assert_eq!(
        code, 0,
        "the checker must not need the store at all: {stdout} {stderr}"
    );
    assert!(report.expect("a report").ok);

    let after = snapshot(&store_root);
    assert_eq!(
        before, after,
        "the checker touched the store it must never open"
    );
    let _ = std::fs::remove_dir_all(&root);
}
