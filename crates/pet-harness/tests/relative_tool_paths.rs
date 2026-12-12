//! 相对路径按回合工作区解析——这是模型的心智"当前目录"。
//!
//! 为什么有这份测试：一次真实 provider 的编码验收里，模型 10 次调用有 9 次撞在
//! `path is not absolute` 上（`evidence/45/d1-coding/FINDING-relative-paths.md`，
//! 逐条事件可查）。报错消息自带教学示例也没教会它，因为它**不知道**工作区的绝对路径。
//!
//! 新契约：
//!   * 绝对路径照旧按契约规范化；
//!   * 相对路径按 `ToolContext::workspace_root` 解析成绝对路径（与 `exec.run` 的
//!     `cwd` 缺省值同一个根）；
//!   * `..` 上穿出工作区仍在**工具层**直接拒绝，于是越界路径永远到不了权限层
//!     （`contracts/permission.md` P37 的原始要求未被放松）。
//!
//! 这些测试断言的是 prepare 的结果与解析后的目标，不看模型怎么说。

#![cfg(windows)]

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::event::Decision;
use pet_kernel::ports::{PermissionMode, PermissionRequest, PreparedCall, Tool, ToolContext};
use pet_permission::{evaluate, EvaluationInputs, PolicyConfig};
use pet_tools::{FsEdit, FsRead, FsWrite};

fn scratch(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-relative-path-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("scratch dir");
    dir
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn context(workspace: &Path) -> ToolContext {
    ToolContext {
        identity: pet_kernel::Identity::new(
            "profile:relative-path",
            "instance:relative-path",
            1,
            "backend:local-harness",
            "session:relative",
            "branch:relative",
        )
        .with_turn("turn:relative")
        .with_operation("operation:relative-1"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

/// Evaluates a prepared call the way the loop does, in the most permissive mode.
fn decide(prepared: &PreparedCall, workspace: &Path) -> pet_kernel::ports::PermissionOutcome {
    let policy = PolicyConfig::for_workspace(&display(workspace), 1);
    let request = PermissionRequest {
        identity: pet_kernel::Identity::new(
            "profile:relative-path",
            "instance:relative-path",
            1,
            "backend:local-harness",
            "session:relative",
            "branch:relative",
        )
        .with_turn("turn:relative")
        .with_operation("operation:relative-1"),
        request_id: "request:perm-relative-1".to_string(),
        descriptor: FsWrite.descriptor(),
        prepared: prepared.clone(),
        permission_revision: 1,
        interactive: false,
        ui_available: false,
        mode: PermissionMode::Yolo,
    };
    let inputs = EvaluationInputs {
        request: &request,
        config: &policy,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    };
    evaluate(&inputs)
}

fn target_of(prepared: &PreparedCall) -> String {
    prepared
        .target
        .normalized_target
        .clone()
        .expect("the prepared call names a resolved target")
}

#[test]
fn the_system_prompt_states_the_workspace_root() {
    // The measured failure was the model guessing absolute paths because nobody ever
    // told it the root (evidence/45/d1-coding/FINDING-relative-paths.md). Whatever else
    // changes, the prompt that the harness builds must carry the root and the path rule.
    let root = pet_kernel::paths::display_path(std::path::Path::new("D:/some/workspace"));
    let config = pet_harness::HarnessConfig::new("store", "D:/some/workspace");
    let prompt = &config.loop_config.system_prompt;
    assert!(
        prompt.contains(&root),
        "prompt did not name the root {root}: {prompt}"
    );
    assert!(
        !prompt.contains("nothing outside the workspace"),
        "the caller layer must not override the live execution tier: {prompt}"
    );
    assert!(
        !prompt.contains("in-workspace `cwd`"),
        "the caller layer must not impose a second cwd fence: {prompt}"
    );
    let lowered = prompt.to_lowercase();
    assert!(
        lowered.contains("relative"),
        "the relative-path rule is missing: {prompt}"
    );
    assert!(
        lowered.contains("exec.run"),
        "the exec.run cwd rule is missing: {prompt}"
    );
}

#[test]
fn a_relative_path_is_resolved_against_the_workspace() {
    let workspace = scratch("resolve");
    let root = display(&workspace).trim_end_matches('/').to_string();
    let tool = FsWrite;
    for (requested, expected_suffix) in [
        ("note.txt", "/note.txt"),
        ("./note.txt", "/note.txt"),
        ("sub/note.txt", "/sub/note.txt"),
        ("docs/FORMAT.md", "/docs/FORMAT.md"),
    ] {
        let prepared = tool
            .prepare(
                &json!({"path": requested, "content": "x"}),
                &context(&workspace),
            )
            .unwrap_or_else(|error| panic!("{requested:?} must resolve, got {}", error.message));
        assert_eq!(
            target_of(&prepared),
            format!("{root}{expected_suffix}"),
            "{requested:?}"
        );
        let outcome = decide(&prepared, &workspace);
        assert_eq!(
            outcome.decision,
            Decision::Allow,
            "{requested:?}: {outcome:?}"
        );
    }
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn readers_and_editors_resolve_the_same_way_as_the_writer() {
    let workspace = scratch("readers");
    std::fs::create_dir_all(workspace.join("sub")).expect("sub dir");
    std::fs::write(workspace.join("sub/note.txt"), "hello").expect("seed file");
    let root = display(&workspace).trim_end_matches('/').to_string();
    let read = FsRead::default()
        .prepare(&json!({"path": "sub/note.txt"}), &context(&workspace))
        .unwrap_or_else(|error| panic!("fs.read must accept a relative path: {}", error.message));
    assert_eq!(target_of(&read), format!("{root}/sub/note.txt"));
    // `fs.edit` additionally requires a prior `fs.read` in the same session, so what this
    // asserts is that the *path* resolution is not what stops it.
    match FsEdit.prepare(
        &json!({"path": "sub/note.txt", "oldText": "hello", "newText": "bye"}),
        &context(&workspace),
    ) {
        Ok(prepared) => assert_eq!(target_of(&prepared), format!("{root}/sub/note.txt")),
        Err(error) => assert!(
            error.message.contains("prior fs.read"),
            "fs.edit must resolve a relative path; it stopped for another reason: {}",
            error.message
        ),
    }
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn a_dotdot_path_cannot_climb_out_of_the_workspace() {
    // The original reason relative paths were refused outright: a `..` segment lets a
    // relative name address something outside the fence. Resolving first keeps that
    // property — the refusal now names the climb instead of the missing drive letter.
    let workspace = scratch("climb");
    let tool = FsWrite;
    for requested in ["../note.txt", "sub/../../note.txt", "./../note.txt"] {
        match tool.prepare(
            &json!({"path": requested, "content": "x"}),
            &context(&workspace),
        ) {
            Ok(prepared) => panic!(
                "{requested:?} was resolved to {:?}; it must be refused at the tool layer",
                prepared.target.normalized_target
            ),
            Err(error) => {
                let message = error.message.to_lowercase();
                assert!(
                    message.contains("climb") || message.contains("outside"),
                    "{requested:?} must be refused for climbing out, got {}",
                    error.message
                );
            }
        }
    }
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn an_absolute_path_is_taken_as_given() {
    let workspace = scratch("absolute");
    let inside = format!("{}/inside.txt", display(&workspace).trim_end_matches('/'));
    let prepared = FsWrite
        .prepare(
            &json!({"path": inside, "content": "ok"}),
            &context(&workspace),
        )
        .unwrap_or_else(|error| {
            panic!(
                "an absolute path inside the workspace must pass: {}",
                error.message
            )
        });
    assert_eq!(target_of(&prepared), inside);
    assert_eq!(decide(&prepared, &workspace).decision, Decision::Allow);

    // Outside the workspace an absolute path is still *prepared* (the fence, not the
    // resolver, owns scope) — it must be denied at evaluation time.
    let outside = scratch("absolute-outside").join("elsewhere.txt");
    let prepared = FsWrite
        .prepare(
            &json!({"path": display(&outside), "content": "ok"}),
            &context(&workspace),
        )
        .expect("an absolute path is still prepared");
    assert_ne!(
        decide(&prepared, &workspace).decision,
        Decision::Allow,
        "a write outside the workspace must not be allowed"
    );
    let _ = std::fs::remove_dir_all(&workspace);
}
