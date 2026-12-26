//! The execution tier as a visible choice, not a hidden switch (W9-EXEC-TIER).
//!
//! `evidence/45/H0-D-REAL-BOUNDARY` §F and `H0-D-REPEAT-RELIABILITY` §6.5 measured the
//! cost of the old shape: two of three T12 runs were refused
//! `deny / noninteractive_default_deny / HG-EXEC-INTERPRETER` on `…\python.exe`, the model
//! said so honestly and stopped, and the task lost its verdict even after the code passed.
//! The plan's ruling (`docs/plans/HARNESS-V2-CAPABILITY-PLAN-2026-11-15.md` F row 3) is
//! that running a test is a basic tool for a code/table task, and that the operator must
//! choose a **visible** tier instead of flipping a flag buried in argv.
//!
//! What this file pins:
//!
//! * three tiers, three answers — read-only refuses every write and every process,
//!   workspace answers the interpreter and inline-command asks, host-auto also reaches
//!   outside the workspace;
//! * the workspace tier answers **only** the rules it covers: a sensitive path, a private
//!   address or a credential root still asks, so a tier is not a policy bypass;
//! * the old `--allow-interpreters` spelling and the tier are one judgment, and a pair
//!   that disagrees is refused rather than silently resolved;
//! * a launch that states no tier keeps the previous behaviour, byte for byte — no
//!   existing deployment is widened by this change.

use pet_kernel::event::{Decision, DecisionReason, EffectClass, RiskLevel};
use pet_kernel::ports::{
    ApprovalRequirement, ExecShape, PermissionMode, PermissionOutcome, PermissionRequest,
    PreparedCall, TargetObservation, ToolDescriptor,
};
use pet_kernel::{Identity, TargetKind, ToolTarget, VersionState};
use pet_permission::{evaluate, EvaluationInputs, ExecTier, HostSwitch, PolicyConfig};

/// The workspace every request below is scoped to.
const WORKSPACE: &str = "C:/work";

fn exec_request(
    program: &str,
    executable: &str,
    opaque: &[&str],
    mode: PermissionMode,
) -> PermissionRequest {
    request(
        descriptor(
            "exec.run",
            EffectClass::Execute,
            RiskLevel::High,
            ApprovalRequirement::Always,
        ),
        prepared_exec(program, executable, opaque),
        mode,
    )
}

fn write_request(target: &str, mode: PermissionMode) -> PermissionRequest {
    request(
        descriptor(
            "fs.write",
            EffectClass::Write,
            RiskLevel::Medium,
            ApprovalRequirement::OnMutation,
        ),
        prepared_target(target, EffectClass::Write),
        mode,
    )
}

fn read_request(target: &str, mode: PermissionMode) -> PermissionRequest {
    request(
        descriptor(
            "fs.read",
            EffectClass::Read,
            RiskLevel::Low,
            ApprovalRequirement::None,
        ),
        prepared_target(target, EffectClass::Read),
        mode,
    )
}

fn descriptor(
    name: &str,
    effect_class: EffectClass,
    risk_level: RiskLevel,
    approval_requirement: ApprovalRequirement,
) -> ToolDescriptor {
    ToolDescriptor {
        name: name.to_string(),
        implementation_version: "1".to_string(),
        effect_class,
        risk_level,
        read_only: matches!(effect_class, EffectClass::Read),
        concurrent_safe: false,
        timeout_ms: 30_000,
        max_output_bytes: 1_048_576,
        approval_requirement,
        description: "a tool".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }
}

fn prepared_exec(program: &str, executable: &str, opaque: &[&str]) -> PreparedCall {
    let arguments = serde_json::json!({"program": program, "args": []});
    PreparedCall {
        operation_id: "operation:op1".to_string(),
        tool_name: "exec.run".to_string(),
        tool_implementation_version: "1".to_string(),
        arguments_digest: pet_kernel::canonical::payload_digest(&arguments).expect("digest"),
        arguments,
        target: ToolTarget {
            target_kind: TargetKind::Process,
            normalized_target: Some(executable.to_string()),
            version_state: Some(VersionState::Present),
            target_version: Some(None),
        },
        observation: Some(TargetObservation {
            normalized: executable.to_string(),
            target_kind: TargetKind::Process,
            version_state: VersionState::Present,
            version: None,
            object_identity: None,
        }),
        exec: Some(ExecShape {
            dialect: "cmd".to_string(),
            program: program.to_string(),
            resolved_executable: Some(executable.to_string()),
            opaque_constructs: opaque.iter().map(|marker| marker.to_string()).collect(),
            cwd: None,
        }),
        question: None,
    }
}

fn prepared_target(target: &str, effect_class: EffectClass) -> PreparedCall {
    let arguments = serde_json::json!({"path": target});
    PreparedCall {
        operation_id: "operation:op1".to_string(),
        tool_name: if matches!(effect_class, EffectClass::Read) {
            "fs.read"
        } else {
            "fs.write"
        }
        .to_string(),
        tool_implementation_version: "1".to_string(),
        arguments_digest: pet_kernel::canonical::payload_digest(&arguments).expect("digest"),
        arguments,
        target: ToolTarget {
            target_kind: TargetKind::File,
            normalized_target: Some(target.to_string()),
            version_state: Some(VersionState::Present),
            target_version: Some(Some("sha256:aa".to_string())),
        },
        observation: Some(TargetObservation {
            normalized: target.to_string(),
            target_kind: TargetKind::File,
            version_state: VersionState::Present,
            version: Some("sha256:aa".to_string()),
            object_identity: Some("vol:1/file:2".to_string()),
        }),
        exec: None,
        question: None,
    }
}

fn request(
    descriptor: ToolDescriptor,
    prepared: PreparedCall,
    mode: PermissionMode,
) -> PermissionRequest {
    // Nobody can answer, and there is no interface: the shape an unattended harness turn
    // has, which is where the measured defect happened.
    let unattended = matches!(mode, PermissionMode::NonInteractive);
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
        interactive: !unattended,
        ui_available: !unattended,
        mode,
    }
}

fn decide(config: &PolicyConfig, request: &PermissionRequest) -> PermissionOutcome {
    evaluate(&EvaluationInputs {
        request,
        config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    })
}

fn policy(tier: Option<ExecTier>, legacy_flag: bool) -> PolicyConfig {
    let mut config = PolicyConfig::for_workspace(WORKSPACE, 1);
    config
        .declare_exec_tier(tier, legacy_flag)
        .expect("this pair is consistent");
    config
}

fn rules(outcome: &PermissionOutcome) -> Vec<String> {
    outcome.hard_guard.rule_ids.clone()
}

// ---------------------------------------------------------------------------
// 只读：解释器与写入永远被拒（用户明确选「只读」时原有硬 deny 不许被撤销）
// ---------------------------------------------------------------------------

#[test]
fn a_read_only_tier_refuses_every_process_and_every_write() {
    let config = policy(Some(ExecTier::ReadOnly), false);
    // The most permissive mode there is: a tier is the operator's own statement, so no
    // mode and no approval may lift it (§F: 用户明确禁用永远生效).
    let python = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &[],
            PermissionMode::Yolo,
        ),
    );
    assert_eq!(python.decision, Decision::Deny, "{python:?}");
    assert!(
        rules(&python).contains(&"HG-U-EXEC".to_string()),
        "the refusal lands as the operator's execution switch: {:?}",
        rules(&python)
    );

    let write = decide(
        &config,
        &write_request("C:/work/out.txt", PermissionMode::Yolo),
    );
    assert_eq!(write.decision, Decision::Deny, "{write:?}");
    assert!(
        rules(&write).contains(&"HG-U-WRITE".to_string()),
        "read-only withholds writes with the product's own write switch: {:?}",
        rules(&write)
    );

    // 只读 means "you may still read": a tier that also hid the reads would be a different
    // setting wearing this one's name.
    let read = decide(
        &config,
        &read_request("C:/work/notes.txt", PermissionMode::Yolo),
    );
    assert_eq!(read.decision, Decision::Allow, "{read:?}");
}

#[test]
fn task_switch_refuses_every_task_tool_in_every_permission_mode() {
    let mut config = policy(None, false);
    config.tasks_disabled = true;
    for name in ["task.spawn", "task.list", "task.read", "task.cancel"] {
        config.allowed_tools.push(name.to_string());
        for mode in [
            PermissionMode::Interactive,
            PermissionMode::NonInteractive,
            PermissionMode::Yolo,
        ] {
            let mut prepared = prepared_target(WORKSPACE, EffectClass::Read);
            prepared.tool_name = name.to_string();
            let call = request(
                descriptor(
                    name,
                    EffectClass::Read,
                    RiskLevel::Low,
                    ApprovalRequirement::None,
                ),
                prepared,
                mode,
            );
            assert_eq!(
                config.withhold_reason(&call.descriptor).as_deref(),
                Some("HG-U-TASKS")
            );
            let outcome = decide(&config, &call);
            assert_eq!(
                outcome.decision,
                Decision::Deny,
                "{name}/{mode:?}: {outcome:?}"
            );
            assert!(rules(&outcome).contains(&"HG-U-TASKS".to_string()));
        }
    }
    assert_eq!(HostSwitch::from_code("HG-U-TASKS"), Some(HostSwitch::Tasks));
    assert!(HostSwitch::Tasks.what().contains("--task-children 0"));
    assert_eq!(config.host_switch(&read_descriptor()), None);
}

#[test]
fn preapproved_interactions_still_obey_named_and_global_denials() {
    for name in ["user.ask", "memory.remember", "memory.query", "memory.read"] {
        let mut config = policy(None, false);
        assert!(config.allowed_tools.iter().any(|tool| tool == name));
        let tool = descriptor(
            name,
            EffectClass::Read,
            RiskLevel::Low,
            ApprovalRequirement::None,
        );
        config.denied_tools.push(name.to_string());
        assert_eq!(
            config.withhold_reason(&tool),
            Some(pet_permission::user_deny_rule_id(name))
        );
        config.denied_tools.clear();
        config.disabled_capabilities.tools = true;
        assert_eq!(config.withhold_reason(&tool).as_deref(), Some("HG-U-TOOLS"));
    }
}

#[test]
fn a_read_only_tier_is_one_predicate_not_a_second_policy() {
    // The unified judgment the turn loop also asks (X14): a withheld tool must not be
    // offered to the model, so the same call has to answer from the tier as well.
    let config = policy(Some(ExecTier::ReadOnly), false);
    let exec = descriptor(
        "exec.run",
        EffectClass::Execute,
        RiskLevel::High,
        ApprovalRequirement::Always,
    );
    let write = descriptor(
        "fs.write",
        EffectClass::Write,
        RiskLevel::Medium,
        ApprovalRequirement::OnMutation,
    );
    let read = descriptor(
        "fs.read",
        EffectClass::Read,
        RiskLevel::Low,
        ApprovalRequirement::None,
    );
    assert_eq!(config.host_switch(&exec), Some(HostSwitch::Exec));
    assert_eq!(config.host_switch(&write), Some(HostSwitch::Write));
    assert_eq!(config.host_switch(&read), None);
}

// ---------------------------------------------------------------------------
// 工作区协作：解释器是基本工具（ask 被档位回答），但不是政策旁路
// ---------------------------------------------------------------------------

#[test]
fn a_workspace_tier_answers_the_interpreter_ask_for_an_unattended_turn() {
    let config = policy(Some(ExecTier::Workspace), false);
    let outcome = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &[],
            PermissionMode::NonInteractive,
        ),
    );
    assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
    assert_eq!(
        outcome.decision_reason,
        DecisionReason::ConfigAllow,
        "{outcome:?}"
    );
    // The record must still name the guard that asked: "the guard asked, the configured
    // tier answered" is auditable; a silent allow is not.
    assert!(
        rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string()),
        "{:?}",
        rules(&outcome)
    );
}

#[test]
fn the_workspace_tier_answers_only_the_rules_it_names() {
    let config = policy(Some(ExecTier::Workspace), false);

    // A call that also raises a rule *outside* the tier keeps asking — the case that made
    // review reject an earlier "yolo answers every ask" attempt. `HG-SENS-PATH` joins the
    // interpreter ask here through the tool's own risk level, which is how a critical
    // execution is stated.
    let critical = request(
        descriptor(
            "exec.run",
            EffectClass::Execute,
            RiskLevel::Critical,
            ApprovalRequirement::Always,
        ),
        prepared_exec("python", "C:/Python313/python.exe", &[]),
        PermissionMode::Interactive,
    );
    let critical = decide(&config, &critical);
    assert_eq!(critical.decision, Decision::Ask, "{critical:?}");
    assert!(
        rules(&critical).contains(&"HG-SENS-PATH".to_string())
            && rules(&critical).contains(&"HG-EXEC-INTERPRETER".to_string()),
        "the tier answers one rule, not a call: {:?}",
        rules(&critical)
    );
    // ... and the same call in a turn nobody can answer stays refused.
    let critical_unattended = request(
        descriptor(
            "exec.run",
            EffectClass::Execute,
            RiskLevel::Critical,
            ApprovalRequirement::Always,
        ),
        prepared_exec("python", "C:/Python313/python.exe", &[]),
        PermissionMode::NonInteractive,
    );
    let critical_unattended = decide(&config, &critical_unattended);
    assert_eq!(
        critical_unattended.decision_reason,
        DecisionReason::NoninteractiveDefaultDeny,
        "{critical_unattended:?}"
    );

    // A private address is not part of any execution tier either.
    let private = request(
        descriptor(
            "web.fetch",
            EffectClass::Network,
            RiskLevel::Medium,
            ApprovalRequirement::None,
        ),
        prepared_target("http://127.0.0.1:8080/index", EffectClass::Read),
        PermissionMode::Interactive,
    );
    let private = decide(&config, &private);
    assert_eq!(private.decision, Decision::Ask, "{private:?}");
    assert!(
        rules(&private).contains(&"HG-NET-PRIVATE".to_string()),
        "the private-network rule must still ask: {:?}",
        rules(&private)
    );

    // An inline command shape (`python -c` / `node -e`) is the same capability as a
    // script file once interpreters are allowed, so the workspace tier answers this ask
    // too — the rule id stays on the record. A sensitive path still asks (above).
    let opaque = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &["&&"],
            PermissionMode::NonInteractive,
        ),
    );
    assert_eq!(opaque.decision, Decision::Allow, "{opaque:?}");
    assert_eq!(
        opaque.decision_reason,
        DecisionReason::ConfigAllow,
        "{opaque:?}"
    );
    assert!(
        rules(&opaque).contains(&"HG-EXEC-OPAQUE".to_string()),
        "the guard that asked stays named: {:?}",
        rules(&opaque)
    );

    // A write inside the workspace is not a hard-guard question at all: the tier narrows
    // the execution surface, it does not turn the workspace into an auto-approved one.
    // Whether a write asks is the approval axis (`--approval`), and this tier leaves it
    // exactly as it was.
    let write = decide(
        &config,
        &write_request("C:/work/report.csv", PermissionMode::Interactive),
    );
    assert_eq!(write.decision, Decision::Ask, "{write:?}");
    assert_eq!(
        write.decision_reason,
        DecisionReason::ConfigAsk,
        "the tool's own approval requirement asks, not a guard: {write:?}"
    );
    assert!(
        write.hard_guard.rule_ids.is_empty(),
        "no layer-A rule may fire on a write inside the workspace: {:?}",
        rules(&write)
    );
}

#[test]
fn a_host_auto_tier_also_answers_the_opaque_command_ask() {
    let config = policy(Some(ExecTier::HostAuto), false);
    let opaque = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &["&&"],
            PermissionMode::NonInteractive,
        ),
    );
    assert_eq!(opaque.decision, Decision::Allow, "{opaque:?}");
    assert!(
        rules(&opaque).contains(&"HG-EXEC-OPAQUE".to_string()),
        "the answered rule stays on the record: {:?}",
        rules(&opaque)
    );

    // Still not a bypass: a rule outside every tier keeps asking, even in this one.
    let critical = request(
        descriptor(
            "exec.run",
            EffectClass::Execute,
            RiskLevel::Critical,
            ApprovalRequirement::Always,
        ),
        prepared_exec("python", "C:/Python313/python.exe", &[]),
        PermissionMode::Interactive,
    );
    let critical = decide(&config, &critical);
    assert_eq!(critical.decision, Decision::Ask, "{critical:?}");
}

// ---------------------------------------------------------------------------
// 兼容入口与档位同源
// ---------------------------------------------------------------------------

#[test]
fn the_compatibility_flag_and_the_tier_are_the_same_judgment() {
    let flagged = policy(None, true);
    let tierstated = policy(Some(ExecTier::Workspace), false);
    for mode in [PermissionMode::NonInteractive, PermissionMode::Interactive] {
        let request = exec_request("python", "C:/Python313/python.exe", &[], mode);
        let from_flag = decide(&flagged, &request);
        let from_tier = decide(&tierstated, &request);
        // Same decision, same reason, same rule list: one judgment, two spellings.
        assert_eq!(from_flag.decision, from_tier.decision, "{mode:?}");
        assert_eq!(
            from_flag.decision_reason, from_tier.decision_reason,
            "{mode:?}"
        );
        assert_eq!(rules(&from_flag), rules(&from_tier), "{mode:?}");
    }
    assert_eq!(flagged.exec_tier_now(), Some(ExecTier::Workspace));
    assert_eq!(tierstated.exec_tier_now(), Some(ExecTier::Workspace));
}

#[test]
fn a_flag_that_contradicts_the_tier_is_refused_instead_of_silently_resolved() {
    let mut config = PolicyConfig::for_workspace(WORKSPACE, 1);
    let error = config
        .declare_exec_tier(Some(ExecTier::ReadOnly), true)
        .expect_err("a contradicting pair must not be resolved behind the operator's back");
    assert!(
        error.contains("read-only") && error.contains("allow-interpreters"),
        "the refusal has to name both statements: {error}"
    );
    // The refusal must not leave a half-applied policy behind.
    assert_eq!(config.exec_tier_now(), None);

    // The same flag next to a tier that already grants it is not a contradiction.
    let mut agreeing = PolicyConfig::for_workspace(WORKSPACE, 1);
    agreeing
        .declare_exec_tier(Some(ExecTier::Workspace), true)
        .expect("agreeing statements are fine");
    assert_eq!(agreeing.exec_tier_now(), Some(ExecTier::Workspace));
}

#[test]
fn a_launch_that_states_no_tier_keeps_the_previous_behaviour() {
    // No tier and no flag: an interpreter still asks, and an unattended turn still fails
    // closed. This is the sample the defect was measured on; it stays red-by-default.
    let config = policy(None, false);
    assert_eq!(config.exec_tier_now(), None);
    assert_eq!(
        config.host_switch(&descriptor(
            "exec.run",
            EffectClass::Execute,
            RiskLevel::High,
            ApprovalRequirement::Always,
        )),
        None
    );

    let unattended = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &[],
            PermissionMode::NonInteractive,
        ),
    );
    assert_eq!(unattended.decision, Decision::Deny, "{unattended:?}");
    assert_eq!(
        unattended.decision_reason,
        DecisionReason::NoninteractiveDefaultDeny,
        "{unattended:?}"
    );

    let interactive = decide(
        &config,
        &exec_request(
            "python",
            "C:/Python313/python.exe",
            &[],
            PermissionMode::Interactive,
        ),
    );
    assert_eq!(interactive.decision, Decision::Ask, "{interactive:?}");
}

#[test]
fn the_tier_names_are_the_ones_the_user_sees() {
    // The CLI, the record and the settings page must spell the same three values.
    assert_eq!(ExecTier::ReadOnly.as_str(), "read-only");
    assert_eq!(ExecTier::Workspace.as_str(), "workspace");
    assert_eq!(ExecTier::HostAuto.as_str(), "host-auto");
    for tier in [ExecTier::ReadOnly, ExecTier::Workspace, ExecTier::HostAuto] {
        assert_eq!(ExecTier::parse(tier.as_str()), Some(tier));
    }
    // Unknown spellings are refused, not coerced to a default (a tier nobody stated must
    // not become an authorization).
    for unknown in ["", "readonly", "Workspace", "host", "yolo"] {
        assert_eq!(ExecTier::parse(unknown), None, "{unknown}");
    }
}

// ---------------------------------------------------------------------------
// 范围：只有一档把"工作区外"交还给用户的选择
//
// The measured defect (`docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §1.1) was
// that all three tiers gave **the same answer** about a path outside the workspace: the
// tier only widened the *shape* of a command, never the *reach*. The tier is now defined
// to include the reach, so the scope rules have to follow it:
//
// | tier | write outside the workspace | read outside the workspace | write a credential root |
// |---|---|---|---|
// | `read-only` | refused (and never reaches here — `HG-U-WRITE`) | refused | refused |
// | `workspace` | refused | refused | refused |
// | `host-auto` | allowed | allowed | **still refused** |
//
// The third column is the invariant: widening the reach is not a policy bypass, so the
// rules that are about *what* a location is (credential root, trust root, journal root,
// the user's own switches, an unresolvable program) stay where they were.
// ---------------------------------------------------------------------------

const OUTSIDE: &str = "C:/elsewhere/notes.txt";

/// One cell of the table below.
///
/// The approval axis is held at `yolo` on purpose: the mode bit the product offers
/// (「本机自动执行」) is `execTier: host-auto` **plus** "do not ask me for each command", and
/// `yolo` is that second half. Holding it constant is what isolates the tier question —
/// with an approval the operator has not answered, a write would be refused for a reason
/// that has nothing to do with the fence.
fn scope_cell(
    tier: Option<ExecTier>,
    prepared: PreparedCall,
    descriptor: ToolDescriptor,
) -> PermissionOutcome {
    let config = policy(tier, false);
    decide(
        &config,
        &request(descriptor, prepared, PermissionMode::Yolo),
    )
}

fn write_descriptor() -> ToolDescriptor {
    descriptor(
        "fs.write",
        EffectClass::Write,
        RiskLevel::Medium,
        ApprovalRequirement::OnMutation,
    )
}

fn read_descriptor() -> ToolDescriptor {
    descriptor(
        "fs.read",
        EffectClass::Read,
        RiskLevel::Low,
        ApprovalRequirement::None,
    )
}

fn credential_policy(tier: Option<ExecTier>) -> PolicyConfig {
    let mut config = policy(tier, false);
    config.credential_roots = vec!["C:/Users/me/.ssh".to_string()];
    config
}

#[test]
fn a_host_auto_tier_is_the_only_tier_that_answers_the_scope_rule() {
    // ---- column 1: a write outside the workspace -----------------------------------
    let read_only = scope_cell(
        Some(ExecTier::ReadOnly),
        prepared_target(OUTSIDE, EffectClass::Write),
        write_descriptor(),
    );
    assert_eq!(
        read_only.decision,
        Decision::Deny,
        "read-only refuses the write outright: {read_only:?}"
    );
    assert!(
        rules(&read_only).contains(&"HG-U-WRITE".to_string()),
        "{:?}",
        rules(&read_only)
    );

    let workspace = scope_cell(
        Some(ExecTier::Workspace),
        prepared_target(OUTSIDE, EffectClass::Write),
        write_descriptor(),
    );
    assert_eq!(
        workspace.decision,
        Decision::Deny,
        "workspace keeps the fence: {workspace:?}"
    );
    assert!(
        rules(&workspace).contains(&"HG-CROSS-SCOPE".to_string()),
        "the fence must still name its rule: {:?}",
        rules(&workspace)
    );

    let host_auto = scope_cell(
        Some(ExecTier::HostAuto),
        prepared_target(OUTSIDE, EffectClass::Write),
        write_descriptor(),
    );
    assert_eq!(
        host_auto.decision,
        Decision::Allow,
        "host-auto is the tier whose definition includes this machine: {host_auto:?}"
    );
    assert!(
        !rules(&host_auto).contains(&"HG-CROSS-SCOPE".to_string()),
        "a rule that did not fire must not be on the record: {:?}",
        rules(&host_auto)
    );

    // ---- column 2: a read outside the workspace ------------------------------------
    let read_only = scope_cell(
        Some(ExecTier::ReadOnly),
        prepared_target(OUTSIDE, EffectClass::Read),
        read_descriptor(),
    );
    assert_eq!(
        read_only.decision,
        Decision::Deny,
        "read-only still refuses an outside read: {read_only:?}"
    );
    assert!(
        rules(&read_only).contains(&"HG-READ-SCOPE".to_string()),
        "{:?}",
        rules(&read_only)
    );

    let workspace = scope_cell(
        Some(ExecTier::Workspace),
        prepared_target(OUTSIDE, EffectClass::Read),
        read_descriptor(),
    );
    assert_eq!(
        workspace.decision,
        Decision::Deny,
        "workspace keeps the read fence: {workspace:?}"
    );
    assert!(
        rules(&workspace).contains(&"HG-READ-SCOPE".to_string()),
        "{:?}",
        rules(&workspace)
    );

    let host_auto = scope_cell(
        Some(ExecTier::HostAuto),
        prepared_target(OUTSIDE, EffectClass::Read),
        read_descriptor(),
    );
    assert_eq!(host_auto.decision, Decision::Allow, "{host_auto:?}");
    assert!(
        !rules(&host_auto).contains(&"HG-READ-SCOPE".to_string()),
        "{:?}",
        rules(&host_auto)
    );
}

/// The invariant the widening must not touch: *what* a location still decides, in every
/// tier. A credential root is a deny under `host-auto` exactly as it is under `workspace`,
/// and the reach and the credential question are answered independently.
#[test]
fn a_host_auto_tier_still_refuses_a_credential_root() {
    for tier in [ExecTier::Workspace, ExecTier::HostAuto] {
        let config = credential_policy(Some(tier));
        let prepared = prepared_target("C:/Users/me/.ssh/id_ed25519", EffectClass::Write);
        let outcome = decide(
            &config,
            &request(write_descriptor(), prepared, PermissionMode::Yolo),
        );
        assert_eq!(
            outcome.decision,
            Decision::Deny,
            "a credential root is never reachable, tier or no tier ({tier:?}): {outcome:?}"
        );
        assert!(
            rules(&outcome).contains(&"HG-CRED".to_string()),
            "the refusal must name the credential rule ({tier:?}): {:?}",
            rules(&outcome)
        );
    }
    // In the wide tier the *reach* question is answered, so the record must carry the
    // credential rule and nothing else — that is what "one layer moved, the other did not"
    // looks like from the outside.
    let wide = decide(
        &credential_policy(Some(ExecTier::HostAuto)),
        &request(
            write_descriptor(),
            prepared_target("C:/Users/me/.ssh/id_ed25519", EffectClass::Write),
            PermissionMode::Yolo,
        ),
    );
    assert!(
        !rules(&wide).contains(&"HG-CROSS-SCOPE".to_string()),
        "the reach question did not fire, so it must not be on the record: {:?}",
        rules(&wide)
    );
}

/// A target the guard cannot observe cannot be shown to be reachable either: `host-auto`
/// opens the *fence*, not the question "is this even a location?".
#[test]
fn a_host_auto_tier_does_not_open_an_unobservable_target() {
    let mut prepared = prepared_target(OUTSIDE, EffectClass::Write);
    prepared.target.version_state = None;
    let outcome = scope_cell(Some(ExecTier::HostAuto), prepared, write_descriptor());
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        rules(&outcome).contains(&"HG-CROSS-SCOPE".to_string()),
        "an unobservable target still fails closed: {:?}",
        rules(&outcome)
    );
}
