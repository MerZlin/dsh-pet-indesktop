//! W36-D4e: what a skill ships *besides* its own body, and the three ways a dependency can be
//! missing.
//!
//! `skill.read` could read one document per skill — SKILL.md — and nothing else, so a skill whose
//! `references/` directory held the checklist it tells the model to follow was half usable: the
//! text said "see references/api.md" and there was no call that could deliver that file. The
//! parameters added in this lane (`relativePath`, `cursor`) answer that, and the five cases below
//! are the gate:
//!
//! * `a_read_without_a_relative_path_is_the_body_it_has_always_been` — the old call is unchanged
//!   to the byte: same body, same digest as the catalog row, no paging pointer, and no reference
//!   file leaking into it.
//! * `a_reference_file_inside_the_skill_is_read_and_carries_its_digest` — the file is delivered
//!   with its own digest (so a page can be pinned to the version it started on), and both
//!   separator spellings name the same file.
//! * `every_way_out_of_the_skill_directory_is_refused_and_says_why` — `..`, absolute, `C:x`,
//!   verbatim, UNC, a directory and a link that resolves outside are each refused, each with a
//!   reason that names the problem; a file that really is next door never comes back.
//! * `a_reference_file_is_read_page_by_page` — the first page says `nextOffset`, the continuation
//!   it names reads exactly the next page, and the pages together are the file byte for byte
//!   (which is also the only way to see that no page cut a character in half).
//! * `a_missing_dependency_is_classified_by_what_is_missing` — a tool, a program and a resource
//!   that are not there are three rows with three classes and three reasons, never one sentence
//!   saying "unavailable"; and a declaration adds no tool.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::CancelToken;
use pet_tools::skills::{
    SkillList, SkillRead, SkillScope, SkillSource, SkillState, SkillsConfig, SkillsState,
};

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w36-skill-relative-{label}-{}-{}",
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

fn context(root: &Path) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:w36s",
            "branch:d4e",
        )
        .with_turn("turn:w36s")
        .with_operation("operation:w36s"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

/// The skill root this file builds: `<temp>/user`, declared as a user-level root.
fn config(root: &Path) -> SkillsConfig {
    SkillsConfig::for_workspace(root).with_source_root(SkillSource::User, root.join("user"))
}

fn write_skill(root: &Path, folder: &str, front: &str, body: &str) -> PathBuf {
    let dir = root.join(folder);
    std::fs::create_dir_all(&dir).expect("skill dir");
    let path = dir.join("SKILL.md");
    std::fs::write(&path, format!("---\n{front}\n---\n{body}\n")).expect("skill file");
    path
}

/// One file the skill ships, at `<skill>/<relative>`.
fn write_file(skill: &Path, relative: &str, body: &str) {
    let path = skill.join(relative.replace('/', std::path::MAIN_SEPARATOR_STR));
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).expect("reference dir");
    }
    std::fs::write(&path, body).expect("reference file");
}

struct FixedState(SkillsState);

impl SkillState for FixedState {
    fn state(&self, _scope: &SkillScope) -> Result<SkillsState, String> {
        Ok(self.0.clone())
    }
}

fn state(disabled: &[&str]) -> Arc<dyn SkillState> {
    Arc::new(FixedState(SkillsState {
        disabled: disabled.iter().map(|name| name.to_string()).collect(),
        source: "test record".to_string(),
        scanned_events: 1,
        scan_truncated: false,
    }))
}

/// A directory link at `link` pointing at `target`.
///
/// A junction on Windows (`mklink /J`, no elevation needed — unlike a symlink), a symlink
/// elsewhere. `false` means the platform refused, and the caller says so instead of passing a
/// test whose fixture never existed.
fn link_dir(target: &Path, link: &Path) -> bool {
    #[cfg(windows)]
    {
        Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(link)
            .arg(target)
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false)
    }
    #[cfg(not(windows))]
    {
        std::os::unix::fs::symlink(target, link).is_ok()
    }
}

/// Runs a call the way the dispatcher does: a call `prepare` refuses never reaches `execute`, and
/// both refusals are answers the reader can act on. Keeping the two shapes in one type is what
/// lets a case assert "refused, and here is why" without caring which layer said it.
fn call(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    root: &Path,
    arguments: Value,
) -> Result<ToolExecution, String> {
    let ctx = context(root);
    match tool.prepare(&arguments, &ctx) {
        Ok(prepared) => Ok(runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()))),
        Err(error) => Err(error.message),
    }
}

fn read(
    runtime: &tokio::runtime::Runtime,
    config: &SkillsConfig,
    root: &Path,
    arguments: Value,
) -> Result<ToolExecution, String> {
    call(
        runtime,
        &SkillRead::new(config.clone(), None),
        root,
        arguments,
    )
}

/// The words of a refusal, whichever layer refused.
fn refusal(result: Result<ToolExecution, String>) -> String {
    match result {
        Err(message) => message,
        Ok(execution) => {
            assert_ne!(
                execution.outcome,
                Outcome::Succeeded,
                "expected a refusal, got an answer: {execution:?}"
            );
            execution.summary
        }
    }
}

fn ok(result: Result<ToolExecution, String>) -> ToolExecution {
    match result {
        Ok(execution) => {
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "expected an answer: {}",
                execution.summary
            );
            execution
        }
        Err(message) => panic!("the call was refused: {message}"),
    }
}

fn body_of(execution: &ToolExecution) -> String {
    String::from_utf8_lossy(&execution.output.clone().unwrap_or_default()).to_string()
}

fn details_of(execution: &ToolExecution) -> Value {
    execution
        .details
        .clone()
        .expect("the answer carries structured facts")
}

// ---------------------------------------------------------------------------
// 1. the call that existed before this lane is the call it was
// ---------------------------------------------------------------------------

#[test]
fn a_read_without_a_relative_path_is_the_body_it_has_always_been() {
    let dir = temp_dir("body");
    let user = dir.join("user");
    write_skill(
        &user,
        "one",
        "name: one\ndescription: the skill",
        "THE-BODY-MARKER\nand a second line",
    );
    // A reference file that is right there: reading the body must not pick it up.
    write_file(
        &user.join("one"),
        "references/api.md",
        "THE-REFERENCE-MARKER\n",
    );
    let config = config(&dir);
    let runtime = runtime();

    let first = ok(read(&runtime, &config, &dir, json!({"name": "one"})));
    let text = body_of(&first);
    assert!(text.contains("THE-BODY-MARKER"), "{text}");
    assert!(
        !text.contains("THE-REFERENCE-MARKER"),
        "the body is one document, not the whole directory: {text}"
    );
    let details = details_of(&first);
    assert!(
        details.get("relativePath").is_none(),
        "a body read names no reference file: {details}"
    );
    assert_eq!(
        details["nextOffset"],
        Value::Null,
        "the body answer has no page pointer, exactly as before: {details}"
    );
    assert_eq!(details["requires"], json!([]), "{details}");

    // The digest is the one the catalog lists for this skill: the body answer is still pinned to
    // the file it read.
    let listing = call(
        &runtime,
        &SkillList::new(config.clone(), None),
        &dir,
        json!({}),
    );
    let report = details_of(&ok(listing));
    let row = report["skills"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == json!("one"))
        .expect("the row")
        .clone();
    assert_eq!(details["digest"], row["digest"], "{details}");

    // Asking twice is the same answer twice: nothing about this call changed shape.
    let second = ok(read(&runtime, &config, &dir, json!({"name": "one"})));
    assert_eq!(second.output, first.output);
    assert_eq!(second.summary, first.summary);

    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 2. the file the skill ships
// ---------------------------------------------------------------------------

#[test]
fn a_reference_file_inside_the_skill_is_read_and_carries_its_digest() {
    let dir = temp_dir("reference");
    let user = dir.join("user");
    write_skill(
        &user,
        "one",
        "name: one\ndescription: ships a reference",
        "see references/api.md",
    );
    let skill = user.join("one");
    write_file(&skill, "references/api.md", "REFERENCE-BODY\n# api\n");
    let bytes = std::fs::read(skill.join("references").join("api.md")).expect("fixture");
    let config = config(&dir);
    let runtime = runtime();

    let execution = ok(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references/api.md"}),
    ));
    let text = body_of(&execution);
    assert!(text.contains("REFERENCE-BODY"), "{text}");
    let details = details_of(&execution);
    assert_eq!(details["relativePath"], json!("references/api.md"));
    assert_eq!(
        details["digest"],
        json!(sha256_digest(&bytes)),
        "the answer carries the digest of the file it delivered: {details}"
    );
    assert_eq!(details["bytes"], json!(bytes.len()));
    assert_eq!(details["eof"], json!(true), "{details}");
    assert_eq!(details["nextOffset"], Value::Null, "{details}");
    assert_eq!(details["authority"], json!("none"), "{details}");
    assert!(
        !details["source"].as_str().unwrap_or_default().is_empty(),
        "the answer says which skill it came from: {details}"
    );

    // Both separators name the same file, on every platform: one rule, one result.
    let backslash = ok(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references\\api.md"}),
    ));
    assert_eq!(backslash.output, execution.output);

    // `expectedDigest` pins the file it names — the reference, not the skill's own body.
    let pin = details["digest"].as_str().unwrap_or_default().to_string();
    let pinned = ok(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references/api.md", "expectedDigest": pin}),
    ));
    assert_eq!(pinned.output, execution.output);
    let refused = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({
            "name": "one",
            "relativePath": "references/api.md",
            "expectedDigest": format!("sha256:{}", "0".repeat(64)),
        }),
    ));
    assert!(
        refused.contains("not the version you asked for"),
        "a pin that does not match is refused in those words: {refused}"
    );

    // A directory is not a file, and the answer says which one it was.
    let refused = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references"}),
    ));
    assert!(refused.contains("is a directory"), "{refused}");

    // A file the skill does not ship is named as missing, not as an empty read.
    let refused = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references/nope.md"}),
    ));
    assert!(
        refused.contains("does not exist inside this skill's own directory"),
        "{refused}"
    );

    // Past the declared limit a reference file is refused with its size: a page answers text,
    // and a file this big is data.
    let oversized = skill.join("references").join("huge.bin");
    std::fs::write(
        &oversized,
        vec![b'x'; pet_tools::skills::SKILL_RESOURCE_MAX_BYTES as usize + 1],
    )
    .expect("oversized fixture");
    let refused = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references/huge.bin"}),
    ));
    assert!(
        refused.contains("larger than the") && refused.contains("fs.read"),
        "an oversized file says its size and where to read it instead: {refused}"
    );
    std::fs::remove_file(&oversized).expect("remove oversized fixture");

    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 3. every way out
// ---------------------------------------------------------------------------

#[test]
fn every_way_out_of_the_skill_directory_is_refused_and_says_why() {
    let dir = temp_dir("escape");
    let user = dir.join("user");
    write_skill(&user, "one", "name: one\ndescription: one", "body");
    write_file(&user.join("one"), "references/api.md", "inside");
    // A file that really is next door. A `..` that worked would read it, so the marker is the
    // proof that nothing did.
    std::fs::write(user.join("one-secret.txt"), "OUTSIDE-THE-SKILL-MARKER").expect("secret");
    let config = config(&dir);
    let runtime = runtime();

    let attempts: Vec<(&str, &str)> = vec![
        ("../one-secret.txt", "climbs out"),
        ("references/../../one-secret.txt", "climbs out"),
        ("..\\one-secret.txt", "climbs out"),
        ("references\\..\\..\\one-secret.txt", "climbs out"),
        // Case is not an escape: both sides of the containment check are the OS's own answer, so
        // a path spelled in another case is either the same file (inside) or still outside.
        ("REFERENCES\\..\\..\\one-secret.txt", "climbs out"),
        ("c:/WINDOWS/win.ini", "absolute"),
        ("C:/Windows/win.ini", "absolute"),
        ("c:\\Windows\\win.ini", "absolute"),
        ("C:x", "absolute"),
        ("/etc/passwd", "absolute"),
        ("\\\\?\\C:\\Windows\\win.ini", "verbatim"),
        ("\\\\.\\C:\\Windows\\win.ini", "verbatim"),
        ("//server/share/api.md", "UNC"),
        ("\\\\server\\share\\api.md", "UNC"),
        ("", "is empty"),
        (".", "the skill's own directory rather than a file"),
        ("references/", "is a directory"),
    ];
    for (attempt, expected) in attempts {
        let answer = refusal(read(
            &runtime,
            &config,
            &dir,
            json!({"name": "one", "relativePath": attempt}),
        ));
        assert!(
            answer.contains(expected),
            "relativePath {attempt:?} should be refused with {expected:?}, said: {answer}"
        );
        assert!(
            !answer.contains("OUTSIDE-THE-SKILL-MARKER"),
            "a refusal may not carry the file it refused: {answer}"
        );
    }

    // A link inside the skill that reaches outside it: the directory link is inside, the file is
    // not, and resolving the path is what makes that visible.
    let outside = dir.join("outside");
    std::fs::create_dir_all(&outside).expect("outside dir");
    std::fs::write(outside.join("secret.txt"), "OUTSIDE-THE-SKILL-MARKER").expect("secret");
    let link = user.join("one").join("linkdir");
    if !link_dir(&outside, &link) {
        panic!("could not create a directory link, so the escape cannot be tested");
    }
    let answer = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "linkdir/secret.txt"}),
    ));
    assert!(
        answer.contains("outside this skill's own directory") || answer.contains("symbolic link"),
        "a link that leaves the skill is refused by name: {answer}"
    );
    assert!(!answer.contains("OUTSIDE-THE-SKILL-MARKER"), "{answer}");

    // A skill that is switched off is not half-readable: the switch covers what it ships, or
    // switching it off would only hide its first file.
    let off = SkillRead::new(config.clone(), Some(state(&["one"])));
    let answer = refusal(call(
        &runtime,
        &off,
        &dir,
        json!({"name": "one", "relativePath": "references/api.md"}),
    ));
    assert!(
        answer.contains("switched off"),
        "a disabled skill's reference file is refused with the switch: {answer}"
    );

    // And a cursor without a file to continue is refused in its own words, because the body is
    // not paged.
    let answer = refusal(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "cursor": 4}),
    ));
    assert!(
        answer.contains("needs `relativePath`") || answer.contains("`relativePath`"),
        "{answer}"
    );

    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 4. one page at a time
// ---------------------------------------------------------------------------

#[test]
fn a_reference_file_is_read_page_by_page() {
    let dir = temp_dir("pages");
    let user = dir.join("user");
    write_skill(
        &user,
        "one",
        "name: one\ndescription: ships a long file",
        "body",
    );
    let skill = user.join("one");
    // Longer than one answer, and every 37th character is multi-byte: a page that cut a
    // character in half would fail to decode, which is what makes the boundary rule visible.
    let mut long = String::new();
    for index in 0..3_000 {
        long.push_str(&format!("line {index} — text\n"));
    }
    long.push_str("THE-TAIL-MARKER\n");
    write_file(&skill, "references/big.txt", &long);
    let bytes = std::fs::read(skill.join("references").join("big.txt")).expect("fixture");

    let config = config(&dir);
    let runtime = runtime();
    let page_budget = SkillRead::new(config.clone(), None)
        .descriptor()
        .max_output_bytes as usize;

    let mut cursor: Option<u64> = None;
    let mut collected: Vec<u8> = Vec::new();
    let mut pages = 0usize;
    loop {
        let mut arguments = json!({"name": "one", "relativePath": "references/big.txt"});
        if let Some(cursor) = cursor {
            arguments["cursor"] = json!(cursor);
        }
        let execution = ok(read(&runtime, &config, &dir, arguments));
        let page = execution.output.clone().unwrap_or_default();
        assert!(
            page.len() <= page_budget,
            "a page stays inside the declared ceiling: {} > {page_budget}",
            page.len()
        );
        assert!(
            std::str::from_utf8(&page).is_ok(),
            "a page never ends inside a UTF-8 character (page {pages})"
        );
        let details = details_of(&execution);
        assert_eq!(details["totalBytes"], json!(bytes.len()));
        assert_eq!(details["bytesRead"], json!(page.len()));
        assert_eq!(details["digest"], json!(sha256_digest(&bytes)));
        if pages == 0 {
            assert_eq!(details["offset"], json!(0), "{details}");
            assert!(execution.truncated, "the first page is not the file");
            assert!(
                !body_of(&execution).contains("THE-TAIL-MARKER"),
                "one page cannot be the whole file"
            );
        }
        collected.extend_from_slice(&page);
        pages += 1;
        match details["nextOffset"].as_u64() {
            Some(next) => {
                // `truncated` means "the reader has not seen the whole file", the same word
                // `fs.read` uses for everything but its last window.
                assert!(
                    execution.truncated,
                    "a page with a next page is not the whole file"
                );
                // The pointer is a call, not a number to reconstruct: it names the same file and
                // the cursor that continues from exactly where this page ended.
                assert_eq!(details["continuation"]["tool"], json!("skill.read"));
                assert_eq!(
                    details["continuation"]["arguments"]["relativePath"],
                    json!("references/big.txt")
                );
                assert_eq!(details["continuation"]["arguments"]["cursor"], json!(next));
                assert_eq!(
                    next,
                    details["offset"].as_u64().unwrap() + page.len() as u64
                );
                assert!(next < bytes.len() as u64);
                cursor = Some(next);
            }
            None => {
                assert_eq!(details["eof"], json!(true), "{details}");
                assert!(!execution.truncated, "the last page is the end");
                assert_eq!(details["continuation"], Value::Null);
                assert!(
                    body_of(&execution).contains("THE-TAIL-MARKER"),
                    "the last page carries the end of the file"
                );
                break;
            }
        }
        assert!(pages < 16, "the pages have to end");
    }
    assert!(pages >= 2, "one page was enough, so paging was not tested");
    assert_eq!(
        collected, bytes,
        "the pages together are the file, byte for byte"
    );

    // A cursor past the end is clamped like `fs.read` clamps an offset: an empty last page, not
    // an error.
    let past = ok(read(
        &runtime,
        &config,
        &dir,
        json!({"name": "one", "relativePath": "references/big.txt", "cursor": bytes.len() + 10}),
    ));
    let details = details_of(&past);
    assert_eq!(details["offset"], json!(bytes.len()), "{details}");
    assert_eq!(details["bytesRead"], json!(0), "{details}");
    assert_eq!(details["eof"], json!(true), "{details}");
    assert_eq!(past.output.unwrap_or_default().len(), 0);

    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 5. three ways to be missing
// ---------------------------------------------------------------------------

#[test]
fn a_missing_dependency_is_classified_by_what_is_missing() {
    let dir = temp_dir("requires");
    let user = dir.join("user");
    write_skill(
        &user,
        "one",
        "name: one\n\
         description: needs three things\n\
         requires-tools: exec.run, exec.absent\n\
         requires-programs: definitely-not-a-program-w36z\n\
         requires-resources: references/present.md, references/absent.md",
        "body",
    );
    write_file(&user.join("one"), "references/present.md", "present");
    let config = SkillsConfig::for_workspace(&dir)
        .with_source_root(SkillSource::User, user.join(""))
        .with_tool_names(vec!["exec.run".to_string(), "fs.read".to_string()]);
    let runtime = runtime();

    let listing = ok(call(
        &runtime,
        &SkillList::new(config.clone(), None),
        &dir,
        json!({}),
    ));
    let report = details_of(&listing);
    let row = report["skills"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == json!("one"))
        .expect("the row");
    let requires = row["requires"]
        .as_array()
        .expect("each declaration is reported, not summarised away")
        .clone();
    assert_eq!(requires.len(), 5, "{requires:?}");

    let verdict = |kind: &str, name: &str| -> Value {
        requires
            .iter()
            .find(|row| row["kind"] == json!(kind) && row["name"] == json!(name))
            .unwrap_or_else(|| panic!("no {kind} row for {name}: {requires:?}"))
            .clone()
    };

    assert_eq!(verdict("tool", "exec.run")["status"], json!("present"));
    let absent_tool = verdict("tool", "exec.absent");
    assert_eq!(absent_tool["status"], json!("missing"), "{absent_tool}");
    assert!(
        absent_tool["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("tool table"),
        "a missing tool says what table it is missing from: {absent_tool}"
    );

    let absent_program = verdict("program", "definitely-not-a-program-w36z");
    assert_eq!(
        absent_program["status"],
        json!("missing"),
        "{absent_program}"
    );
    assert!(
        absent_program["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("PATH"),
        "a missing program says it is not on PATH: {absent_program}"
    );

    assert_eq!(
        verdict("resource", "references/present.md")["status"],
        json!("present")
    );
    let absent_resource = verdict("resource", "references/absent.md");
    assert_eq!(
        absent_resource["status"],
        json!("missing"),
        "{absent_resource}"
    );
    assert!(
        absent_resource["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("does not exist"),
        "a missing resource is a file the skill does not ship: {absent_resource}"
    );

    // The three classes are visible in the line a reader sees, one by one — not as one sentence
    // saying the skill is unavailable.
    let text = body_of(&listing);
    assert!(text.contains("missing: "), "{text}");
    assert!(text.contains("tool exec.absent"), "{text}");
    assert!(
        text.contains("program definitely-not-a-program-w36z"),
        "{text}"
    );
    assert!(text.contains("resource references/absent.md"), "{text}");
    assert_eq!(report["authority"], json!("none"), "{report}");

    // Reading the body carries the same classification, so a model that read the skill and did
    // not read the catalog still knows what is missing.
    let execution = ok(read(&runtime, &config, &dir, json!({"name": "one"})));
    let details = details_of(&execution);
    assert_eq!(details["requires"], json!(requires), "{details}");
    assert!(
        execution
            .summary
            .contains("declared dependency(ies) are missing"),
        "{}",
        execution.summary
    );

    // A declaration is not a grant: the tool it asked for is still not in the table.
    assert!(
        !pet_tools::registry(&dir)
            .names()
            .iter()
            .any(|name| name == "exec.absent"),
        "a skill cannot add a tool by declaring it needs one"
    );

    // Without the tool table, the tool class says so instead of accusing: a build that cannot see
    // the table must not report a tool that is right there as missing.
    let unwired =
        SkillsConfig::for_workspace(&dir).with_source_root(SkillSource::User, user.join(""));
    let listing = ok(call(
        &runtime,
        &SkillList::new(unwired, None),
        &dir,
        json!({}),
    ));
    let report = details_of(&listing);
    let row = report["skills"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == json!("one"))
        .expect("the row");
    let tool_row = row["requires"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == json!("exec.run"))
        .expect("the present tool")
        .clone();
    assert_eq!(
        tool_row["status"],
        json!("unverifiable"),
        "no table means no verdict, not a wrong one: {tool_row}"
    );
    assert!(
        tool_row["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("not handed the tool table"),
        "{tool_row}"
    );

    let _ = std::fs::remove_dir_all(&dir);
}
