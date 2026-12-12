//! W45-SKILLS-LANE: the one file a skill's switch lives in.
//!
//! The end-to-end claim (the page's switch and the model's switch cannot disagree) is driven in
//! `crates/pet-harness/tests/h0_w45_skills_lane.rs` through the real harness. What that test can
//! only see from the outside is the *shape* of the file, and the shape is a contract with the
//! product: `skill_catalog._write_store` writes `{"version": 1, "disabled": [...]}` with sorted,
//! deduped names, and reads the same three things back. These tests pin this side of it — a format
//! this build writes that the page cannot read is exactly the defect the lane exists to remove.

use std::path::PathBuf;

use pet_tools::skills::SkillStateFile;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w45-skill-file-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

#[test]
fn a_missing_file_is_an_empty_list_and_a_write_creates_the_product_shape() {
    let root = temp_root("roundtrip");
    let file = SkillStateFile::new(root.join("harness").join("skills.json"));
    assert!(
        file.read()
            .expect("a missing file is not a failure")
            .is_empty(),
        "a user who never switched anything off has no file, and that means nothing is off"
    );

    file.write(&[
        "second".to_string(),
        "first".to_string(),
        "first".to_string(),
    ])
    .expect("write");
    assert_eq!(
        file.read().expect("read back"),
        vec!["first".to_string(), "second".to_string()],
        "sorted and deduped, so a page and a model that both sort cannot disagree about order"
    );

    let text = std::fs::read_to_string(file.path()).expect("file");
    let value: serde_json::Value = serde_json::from_str(&text).expect("json");
    assert_eq!(value["version"], serde_json::json!(1), "{text}");
    assert_eq!(
        value["disabled"],
        serde_json::json!(["first", "second"]),
        "{text}"
    );
    assert!(
        !root.join("harness").join("skills.json.tmp").exists(),
        "the temporary file the write goes through must not be left behind"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_write_keeps_the_version_the_page_wrote() {
    let root = temp_root("version");
    let path = root.join("skills.json");
    std::fs::write(&path, "{\"version\": 7, \"disabled\": []}").expect("seed");
    let file = SkillStateFile::new(&path);
    file.write(&["release".to_string()]).expect("write");
    let value: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&path).expect("file")).expect("json");
    assert_eq!(
        value["version"],
        serde_json::json!(7),
        "a file the product wrote states its version, and rewriting it must not downgrade that"
    );
    assert_eq!(value["disabled"], serde_json::json!(["release"]));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_file_this_build_cannot_read_is_an_error_not_an_empty_list() {
    let root = temp_root("corrupt");
    let path = root.join("skills.json");
    for text in [
        "not json at all",
        "{\"disabled\": \"release\"}",
        "{\"disabled\": [{\"name\": \"release\"}]}",
    ] {
        std::fs::write(&path, text).expect("seed");
        let file = SkillStateFile::new(&path);
        let answer = file.read();
        assert!(
            answer.is_err(),
            "{text} must not be read as `nothing is disabled` — that would switch every skill \
             back on: {answer:?}"
        );
        assert!(
            file.write(&["release".to_string()]).is_err(),
            "{text} must not be overwritten: the list that is there could not be preserved"
        );
        assert_eq!(
            std::fs::read_to_string(&path).expect("file"),
            text,
            "a refused write leaves the file exactly as it was"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
