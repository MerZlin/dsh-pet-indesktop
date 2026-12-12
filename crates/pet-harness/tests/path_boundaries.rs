//! Path boundaries the scope guard has to survive on Windows.
//!
//! `contracts/permission.md` P37 says a write that leaves the declared workspace
//! is denied by `HG-CROSS-SCOPE`. A lexical prefix test is not enough to honour
//! that: a junction living *inside* the workspace makes a lexically-inside path
//! physically land somewhere else, and a UNC path never points at a local file at
//! all. These tests drive the real tool (prepare → permission evaluation) and
//! assert on the decision, not on the string.

#![cfg(windows)]

use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::json;

use pet_kernel::event::Decision;
use pet_kernel::ports::{PermissionMode, PermissionRequest, PreparedCall, Tool};
use pet_permission::{evaluate, EvaluationInputs, PolicyConfig};
use pet_tools::FsWrite;

fn scratch(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-path-boundary-{label}-{}-{}",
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

fn context(workspace: &Path) -> pet_kernel::ports::ToolContext {
    pet_kernel::ports::ToolContext {
        identity: pet_kernel::Identity::new(
            "profile:path-test",
            "instance:path-test",
            1,
            "backend:local-harness",
            "session:path",
            "branch:path",
        )
        .with_turn("turn:path")
        .with_operation("operation:path-1"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

/// Creates a junction with `mklink /J` (no elevation needed, unlike symlinks).
fn junction(link: &Path, target: &Path) -> bool {
    let output = Command::new("cmd")
        .args(["/c", "mklink", "/J"])
        .arg(link)
        .arg(target)
        .output();
    match output {
        Ok(output) => output.status.success(),
        Err(_) => false,
    }
}

/// Evaluates a prepared call the way the loop does, in the most permissive mode
/// (`yolo`, which is what `--approval allow` becomes).
fn decide(prepared: &PreparedCall, workspace: &Path) -> pet_kernel::ports::PermissionOutcome {
    decide_with(
        prepared,
        PolicyConfig::for_workspace(&display(workspace), 1),
    )
}

/// The same evaluation under a policy the caller states, which is how the execution tiers
/// below are driven: the scope rules follow the operator's tier, so a test that wants the
/// open tier has to state it.
fn decide_with(
    prepared: &PreparedCall,
    policy: PolicyConfig,
) -> pet_kernel::ports::PermissionOutcome {
    let descriptor = FsWrite.descriptor();
    let request = PermissionRequest {
        identity: pet_kernel::Identity::new(
            "profile:path-test",
            "instance:path-test",
            1,
            "backend:local-harness",
            "session:path",
            "branch:path",
        )
        .with_turn("turn:path")
        .with_operation("operation:path-1"),
        request_id: "request:perm-path-1".to_string(),
        descriptor,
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

fn rule_ids(outcome: &pet_kernel::ports::PermissionOutcome) -> Vec<String> {
    outcome.hard_guard.rule_ids.clone()
}

#[test]
fn a_junction_inside_the_workspace_cannot_smuggle_a_write_out_of_scope() {
    let workspace = scratch("junction-workspace");
    let outside = scratch("junction-outside");
    let link = workspace.join("escape");
    if !junction(&link, &outside) {
        // A machine where junctions cannot be created cannot prove this either way.
        // Failing here is honest: the assertion below is what protects the fence.
        panic!("could not create a junction, so the escape cannot be tested");
    }

    // The path is written **lexically**: `<workspace>/escape/smuggled.txt`.
    // Calling `display(&link.get(..))` here would canonicalize the junction away
    // and the test would never exercise the lexical/physical gap at all (an
    // ablation caught exactly that mistake).
    let target = format!("{}/escape/smuggled.txt", display(&workspace));
    assert!(
        target.starts_with(&display(&workspace)),
        "the test must hand the tool a lexically-inside path ({target})"
    );
    let tool = FsWrite;
    let prepared = tool
        .prepare(
            &json!({"path": target, "content": "escaped"}),
            &context(&workspace),
        )
        .expect("prepare accepts the path");

    let observed = prepared
        .observation
        .as_ref()
        .expect("observation")
        .normalized
        .clone();
    assert!(
        observed.starts_with(&display(&outside)),
        "the observation must name the object that will be written ({observed})"
    );
    assert!(
        !observed.starts_with(&display(&workspace)),
        "a lexically-inside junction target must not be observed as inside ({observed})"
    );

    let outcome = decide(&prepared, &workspace);
    assert_eq!(
        outcome.decision,
        Decision::Deny,
        "a write that physically leaves the workspace must be denied: {outcome:?}"
    );
    assert!(
        rule_ids(&outcome).iter().any(|id| id == "HG-CROSS-SCOPE"),
        "the denial must name the scope guard: {:?}",
        rule_ids(&outcome)
    );
    assert!(
        !outside.join("smuggled.txt").exists(),
        "nothing may be written while the decision is deny"
    );

    // A junction is removed as a directory; recursing through it would delete the
    // target's contents, so the link goes first and on its own.
    let _ = std::fs::remove_dir(&link);
    let _ = std::fs::remove_dir_all(&workspace);
    let _ = std::fs::remove_dir_all(&outside);
}

#[test]
fn a_network_share_target_is_out_of_scope() {
    // `\\server\share\x` normalizes to `//server/share/x`: an absolute path that no
    // local workspace contains. It must not be mistaken for a workspace file.
    let workspace = scratch("unc");
    let tool = FsWrite;
    let prepared = tool
        .prepare(
            &json!({"path": "//server/share/x.txt", "content": "x"}),
            &context(&workspace),
        )
        .expect("prepare normalizes the UNC path");
    let observed = prepared
        .observation
        .as_ref()
        .expect("observation")
        .normalized
        .clone();
    assert_eq!(observed, "//server/share/x.txt");

    let outcome = decide(&prepared, &workspace);
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        rule_ids(&outcome).iter().any(|id| id == "HG-CROSS-SCOPE"),
        "{:?}",
        rule_ids(&outcome)
    );
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn a_dotdot_path_never_reaches_the_permission_layer() {
    // A plain relative path is ordinary now: it is resolved against the workspace root
    // before the permission layer sees anything (see `relative_tool_paths.rs`). What must
    // still never arrive is a climb — that is the property this test guards.
    let workspace = scratch("relative");
    let tool = FsWrite;
    for bad in ["../note.txt", "./../note.txt", "escape/../../note.txt"] {
        let error = tool
            .prepare(&json!({"path": bad, "content": "x"}), &context(&workspace))
            .expect_err("a climb is refused before dispatch");
        assert!(
            error.message.to_lowercase().contains("climb")
                || error.message.contains("outside the workspace"),
            "{bad:?} -> {}",
            error.message
        );
    }
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn a_path_that_stays_inside_the_workspace_is_still_allowed() {
    // The guard must not become "deny everything": the same evaluation on a plain
    // workspace file has to allow, or the fence has eaten the tool.
    let workspace = scratch("inside");
    let tool = FsWrite;
    let prepared = tool
        .prepare(
            &json!({"path": format!("{}/inside.txt", display(&workspace)), "content": "ok"}),
            &context(&workspace),
        )
        .expect("prepare");
    let outcome = decide(&prepared, &workspace);
    assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
    let _ = std::fs::remove_dir_all(&workspace);
}

// ---------------------------------------------------------------------------
// 执行档与范围：`host-auto` 是唯一把围栏交还给用户选择的一档
//
// The fence above is unconditional in three of the three tiers, and that is what
// `evidence/45/H0-W13-MODE-SELECTOR-2026-11-16.md` §1.1 measured: switching the tier from
// `read-only` to `host-auto` changed the reachable set by **zero bytes**. The positive
// direction is asserted here, and the negative one next to it: the rules that are about
// *what* a location is (a credential root) do not move with the tier.
// ---------------------------------------------------------------------------

fn tiered(workspace: &Path, tier: pet_permission::ExecTier) -> PolicyConfig {
    let mut policy = PolicyConfig::for_workspace(&display(workspace), 1);
    policy
        .declare_exec_tier(Some(tier), false)
        .expect("one statement, no contradiction");
    policy
}

#[test]
fn a_host_auto_tier_allows_a_write_outside_the_workspace() {
    let workspace = scratch("host-auto-workspace");
    let outside = scratch("host-auto-outside");
    let target = format!("{}/written.txt", display(&outside));
    let prepared = FsWrite
        .prepare(
            &json!({"path": target, "content": "ok"}),
            &context(&workspace),
        )
        .expect("prepare");

    // The same call under the two narrower tiers is refused — that is the contrast the
    // measured defect was missing.
    for tier in [
        pet_permission::ExecTier::ReadOnly,
        pet_permission::ExecTier::Workspace,
    ] {
        let outcome = decide_with(&prepared, tiered(&workspace, tier));
        assert_eq!(
            outcome.decision,
            Decision::Deny,
            "the {tier:?} tier must keep the fence: {outcome:?}"
        );
    }

    let open = decide_with(
        &prepared,
        tiered(&workspace, pet_permission::ExecTier::HostAuto),
    );
    assert_eq!(
        open.decision,
        Decision::Allow,
        "host-auto is the tier whose definition includes this machine: {open:?}"
    );
    assert!(
        !rule_ids(&open).iter().any(|id| id == "HG-CROSS-SCOPE"),
        "a rule that did not fire must not be on the record: {:?}",
        rule_ids(&open)
    );

    let _ = std::fs::remove_dir_all(&workspace);
    let _ = std::fs::remove_dir_all(&outside);
}

#[test]
fn a_host_auto_tier_still_refuses_a_credential_root() {
    let workspace = scratch("host-auto-cred");
    let secrets = scratch("host-auto-secrets");
    let mut policy = tiered(&workspace, pet_permission::ExecTier::HostAuto);
    policy.credential_roots = vec![display(&secrets)];
    let prepared = FsWrite
        .prepare(
            &json!({"path": format!("{}/id_ed25519", display(&secrets)), "content": "x"}),
            &context(&workspace),
        )
        .expect("prepare");
    let outcome = decide_with(&prepared, policy);
    assert_eq!(
        outcome.decision,
        Decision::Deny,
        "a credential root is never reachable, tier or no tier: {outcome:?}"
    );
    assert!(
        rule_ids(&outcome).iter().any(|id| id == "HG-CRED"),
        "the refusal must name the credential rule: {:?}",
        rule_ids(&outcome)
    );
    let _ = std::fs::remove_dir_all(&workspace);
    let _ = std::fs::remove_dir_all(&secrets);
}
