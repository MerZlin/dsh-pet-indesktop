//! The new tools go through the permission layer like every other tool.
//!
//! `fs.edit` and `doc.replace` are the first write tools that rewrite an existing
//! document rather than replace a file wholesale, so the gate matters more than
//! usual: a bypass would let a model edit files nobody approved. This test drives
//! the real registry and the real policy engine — no stub tool, no hand-built
//! descriptor — and checks both halves of the gate:
//!
//! * a user deny lands in layer A and never reaches the tool, leaving the file
//!   untouched;
//! * without a standing approval the decision is `ask`, not `allow`, so the write
//!   cannot happen without someone answering.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::event::{Decision, EffectClass};
use pet_kernel::ports::{ApprovalRequirement, PermissionMode, PermissionRequest, ToolContext};
use pet_kernel::Identity;
use pet_permission::{evaluate, EvaluationInputs, PolicyConfig};
use pet_tools::registry;

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-gate-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:t1")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: false,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

fn request(
    descriptor: pet_kernel::ports::ToolDescriptor,
    prepared: pet_kernel::ports::PreparedCall,
) -> PermissionRequest {
    PermissionRequest {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        ),
        request_id: "request:r1".to_string(),
        descriptor,
        prepared,
        permission_revision: 1,
        interactive: true,
        ui_available: true,
        mode: PermissionMode::Interactive,
    }
}

fn read_through_the_real_tool(root: &Path, path: &Path) {
    let ctx = context(root, "operation:read");
    let tool = registry(root)
        .get("fs.read")
        .expect("fs.read is registered");
    let prepared = tool
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(path)}),
            &ctx,
        )
        .expect("prepare fs.read");
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime")
        .block_on(tool.execute(&prepared, ctx, pet_kernel::CancelToken::new()));
}

#[test]
fn the_registry_exposes_the_new_tools_with_their_permission_classification() {
    let dir = temp_dir("registry");
    let tools = registry(&dir);
    for (name, effect, requirement) in [
        ("fs.search", EffectClass::Read, ApprovalRequirement::None),
        ("fs.glob", EffectClass::Read, ApprovalRequirement::None),
        (
            "fs.edit",
            EffectClass::Write,
            ApprovalRequirement::OnMutation,
        ),
        ("doc.read", EffectClass::Read, ApprovalRequirement::None),
        (
            "doc.replace",
            EffectClass::Write,
            ApprovalRequirement::OnMutation,
        ),
    ] {
        let tool = tools
            .get(name)
            .unwrap_or_else(|| panic!("{name} is not registered"));
        let descriptor = tool.descriptor();
        assert_eq!(descriptor.effect_class, effect, "{name}");
        assert_eq!(descriptor.approval_requirement, requirement, "{name}");
        assert_eq!(descriptor.read_only, !effect.is_mutating(), "{name}");
    }
    let _ = std::fs::remove_dir_all(&dir);
}

/// The read fence, through the real registry and the real policy engine.
///
/// `fs.read` refuses an outside path at `prepare` (so the model gets a diagnosable
/// error), which means the *permission* rule needs a hand-built observation to be
/// exercised: that is the path a read tool without a self-check takes, and the rule
/// has to hold there too. The descriptor and the policy are the real ones.
#[test]
fn a_read_outside_the_workspace_is_denied_through_the_registry() {
    let dir = temp_dir("read-scope");
    let outside = temp_dir("read-scope-outside");
    std::fs::write(outside.join("fixture.json"), b"{}").expect("fixture");
    let tools = registry(&dir);
    let tool = tools.get("fs.read").expect("fs.read is registered");

    // The tool itself refuses the argument before it becomes a call.
    let error = tool
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&outside.join("fixture.json"))}),
            &context(&dir, "operation:read-outside"),
        )
        .expect_err("the tool refuses a path outside the fence");
    assert!(
        error.message.contains("outside the workspace"),
        "{}",
        error.message
    );

    // And the permission layer denies the same target on its own: the fence is not a
    // property of one tool's argument validation.
    let target = pet_kernel::paths::display_path(&outside.join("fixture.json"));
    let prepared = pet_kernel::ports::PreparedCall {
        question: None,
        operation_id: "operation:read-outside".to_string(),
        tool_name: "fs.read".to_string(),
        tool_implementation_version: "1".to_string(),
        arguments: json!({"path": target}),
        arguments_digest: pet_kernel::canonical::payload_digest(&json!({"path": target}))
            .expect("digest"),
        target: pet_kernel::ToolTarget {
            target_kind: pet_kernel::TargetKind::File,
            normalized_target: Some(target.clone()),
            version_state: Some(pet_kernel::VersionState::Present),
            target_version: Some(Some("sha256:bb".to_string())),
        },
        observation: Some(pet_kernel::ports::TargetObservation {
            normalized: target,
            target_kind: pet_kernel::TargetKind::File,
            version_state: pet_kernel::VersionState::Present,
            version: Some("sha256:bb".to_string()),
            object_identity: Some("file:2".to_string()),
        }),
        exec: None,
    };
    let config = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&dir), 1);
    let outcome = evaluate(&EvaluationInputs {
        request: &request(tool.descriptor(), prepared),
        config: &config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    });
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-READ-SCOPE"),
        "{outcome:?}"
    );
    let _ = std::fs::remove_dir_all(&dir);
    let _ = std::fs::remove_dir_all(&outside);
}

#[test]
fn a_denied_fs_edit_never_touches_the_file() {
    let dir = temp_dir("deny-edit");
    let file = dir.join("notes.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    read_through_the_real_tool(&dir, &file);

    let ctx = context(&dir, "operation:edit");
    let tools = registry(&dir);
    let tool = tools.get("fs.edit").expect("fs.edit is registered");
    let prepared = tool
        .prepare(
            &json!({
                "path": pet_kernel::paths::display_path(&file),
                "oldText": "beta",
                "newText": "BETA"
            }),
            &ctx,
        )
        .expect("prepare fs.edit");

    let mut config = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&dir), 1);
    config.denied_tools = vec!["fs.edit".to_string()];
    let outcome = evaluate(&EvaluationInputs {
        request: &request(tool.descriptor(), prepared),
        config: &config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    });
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    // The loop never calls execute for a denied call; nothing was written.
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\n",
        "a denied edit must leave the file alone"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The widened `doc.replace` operations are still writes: inserting paragraphs and
/// filling a cell need an approval like any other mutation, and an unanswered ask
/// leaves the file byte for byte as it was.
#[test]
fn the_new_doc_replace_operations_ask_and_write_nothing_without_an_answer() {
    let dir = temp_dir("ask-docops");
    let fixture =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures/template.docx");
    let file = dir.join("template.docx");
    std::fs::copy(&fixture, &file).expect("fixture copy");
    let before = std::fs::read(&file).expect("bytes");

    let ctx = context(&dir, "operation:docread");
    let tools = registry(&dir);
    let reader = tools.get("doc.read").expect("doc.read is registered");
    let prepared = reader
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&file)}),
            &ctx,
        )
        .expect("prepare doc.read");
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime")
        .block_on(reader.execute(&prepared, ctx.clone(), pet_kernel::CancelToken::new()));

    let config = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&dir), 1);
    let replacer = tools.get("doc.replace").expect("doc.replace is registered");
    for arguments in [
        json!({
            "path": pet_kernel::paths::display_path(&file),
            "operation": "insertParagraphs",
            "anchorText": "居中说明：",
            "newText": "正文"
        }),
        json!({
            "path": pet_kernel::paths::display_path(&file),
            "operation": "fillCell",
            "label": "学生姓名：",
            "newText": "张三"
        }),
        json!({
            "path": pet_kernel::paths::display_path(&file),
            "oldText": "重复标记",
            "newText": "改写",
            "all": true
        }),
    ] {
        let prepared = replacer
            .prepare(&arguments, &ctx)
            .expect("prepare doc.replace");
        let outcome = evaluate(&EvaluationInputs {
            request: &request(replacer.descriptor(), prepared),
            config: &config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(
            outcome.decision,
            Decision::Ask,
            "{arguments}: a write must not be allowed silently"
        );
        assert_eq!(
            std::fs::read(&file).expect("bytes"),
            before,
            "{arguments}: nothing may be written before the approval is answered"
        );
    }
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn an_unapproved_doc_replace_asks_instead_of_writing() {
    let dir = temp_dir("ask-docreplace");
    let fixture =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures/report.docx");
    let file = dir.join("report.docx");
    std::fs::copy(&fixture, &file).expect("fixture copy");
    let before = std::fs::read(&file).expect("bytes");

    // doc.replace requires a prior doc.read in this session, so go through the
    // real reader first.
    let ctx = context(&dir, "operation:docread");
    let tools = registry(&dir);
    let reader = tools.get("doc.read").expect("doc.read is registered");
    let prepared = reader
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&file)}),
            &ctx,
        )
        .expect("prepare doc.read");
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime")
        .block_on(reader.execute(&prepared, ctx.clone(), pet_kernel::CancelToken::new()));

    let replacer = tools.get("doc.replace").expect("doc.replace is registered");
    let prepared = replacer
        .prepare(
            &json!({
                "path": pet_kernel::paths::display_path(&file),
                "oldText": "待补完的实验数据",
                "newText": "已完成的三组数据"
            }),
            &ctx,
        )
        .expect("prepare doc.replace");
    let config = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&dir), 1);
    let outcome = evaluate(&EvaluationInputs {
        request: &request(replacer.descriptor(), prepared),
        config: &config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    });
    assert_eq!(
        outcome.decision,
        Decision::Ask,
        "a write tool must not be allowed silently: {outcome:?}"
    );
    assert_eq!(
        std::fs::read(&file).expect("bytes"),
        before,
        "nothing may be written before the approval is answered"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
