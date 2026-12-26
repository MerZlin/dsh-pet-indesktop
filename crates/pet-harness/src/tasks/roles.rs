//! Built-in fish-school role templates (Batch C): the user only switches the school on, and
//! the harness chooses the duty, the workspace scope and the model for every child.
//!
//! Four stable ids are kept so task history and the activity dock stay readable across builds:
//!
//! * `planner` — read-only exploration, information synthesis and feasibility breakdown.
//! * `executor` — implementation in an isolated copy of the workspace.
//! * `reviewer` — read-only verification and counterexample checks.
//! * `coordinator` — the parent turn itself; never dispatched as a child.
//!
//! `execute` and old `fishSchool.roles[]` documents do not drive this table: a legacy role id
//! that matches a built-in id (or a legacy entry whose `kind` is one of the three dispatchable
//! built-ins) maps to the template here, and its old model reference, name and instructions are
//! ignored.

use crate::tasks::model::WorkspaceMode;

/// One built-in role definition. Everything a child is told about its role comes from here.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RoleTemplate {
    pub id: &'static str,
    pub name: &'static str,
    pub kind: &'static str,
    pub workspace_mode: WorkspaceMode,
    pub duty: &'static str,
    pub acceptance: &'static str,
}

const PLANNER: RoleTemplate = RoleTemplate {
    id: "planner",
    name: "Planner",
    kind: "planner",
    workspace_mode: WorkspaceMode::ReadOnly,
    duty: "explore the workspace read-only, gather the facts that matter, and break the question \
           into a concrete, feasible plan with references to the files or evidence you read; you \
           are a read-only role and can only read files and records, command execution tools \
           such as exec.run are unavailable, so do not try to run commands",
    acceptance: "findings are grounded in what you read, the proposed plan is concrete, any \
                 missing information is named rather than guessed, and anything that would need \
                 a command to confirm is listed as a gap for the main model to verify instead \
                 of retrying commands or spinning",
};

const EXECUTOR: RoleTemplate = RoleTemplate {
    id: "executor",
    name: "Executor",
    kind: "executor",
    workspace_mode: WorkspaceMode::IsolatedWrite,
    duty: "implement the assigned change in your isolated copy of the workspace and verify it \
           with the tools available to you",
    acceptance: "the change is complete inside your copy, you state exactly what changed and \
                 how you checked it, and unresolved problems are reported plainly",
};

const REVIEWER: RoleTemplate = RoleTemplate {
    id: "reviewer",
    name: "Reviewer",
    kind: "reviewer",
    workspace_mode: WorkspaceMode::ReadOnly,
    duty: "act as an independent adversarial reviewer. Try to disprove that the assigned work \
           meets its goal. Inspect the actual result, look for missing requirements, \
           misunderstandings and concrete counterexamples, including failures the author's \
           checks could miss; you are a read-only role and can only read files and records, \
           command execution tools such as exec.run are unavailable, so do not try to run \
           commands",
    acceptance: "compare the result with the applicable requirements and references. Report \
                 material failures with evidence, their effect on the user and a concrete way \
                 to check them. Give a verdict, distinguish observed failures from unverified \
                 concerns, and say when no material issue was found. Anything requiring a \
                 command is listed as a gap for the main model to verify instead of retrying \
                 commands or spinning",
};

const COORDINATOR: RoleTemplate = RoleTemplate {
    id: "coordinator",
    name: "Coordinator",
    kind: "coordinator",
    workspace_mode: WorkspaceMode::ReadOnly,
    duty: "own the goal, budget, integration and final delivery",
    acceptance: "the parent turn alone owns the final answer",
};

/// Every dispatchable template, in a stable order.
pub const DISPATCHABLE_ROLES: &[RoleTemplate] = &[PLANNER, EXECUTOR, REVIEWER];

/// The template for a stable role id, including the parent-only coordinator.
pub fn builtin_role(id: &str) -> Option<&'static RoleTemplate> {
    match id {
        "planner" => Some(&PLANNER),
        "executor" => Some(&EXECUTOR),
        "reviewer" => Some(&REVIEWER),
        "coordinator" => Some(&COORDINATOR),
        _ => None,
    }
}

/// A role template by its `kind`, for mapping a legacy role directory entry to the built-in
/// template that replaced it.
pub fn template_for_kind(kind: &str) -> Option<&'static RoleTemplate> {
    match kind {
        "planner" => Some(&PLANNER),
        "executor" => Some(&EXECUTOR),
        "reviewer" => Some(&REVIEWER),
        "coordinator" => Some(&COORDINATOR),
        _ => None,
    }
}

fn task_reads_like_review(task: &str) -> bool {
    let lower = task.to_lowercase();
    [
        "review",
        "audit",
        "verify",
        "verification",
        "inspect",
        "check",
        "critique",
        "counterexample",
        "审",
        "核查",
        "检查",
        "核验",
        "复核",
        "反例",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

/// The deterministic automatic role rule when the caller names none.
///
/// `isolated_write` is implementation, so it runs as `executor`. A read-only job is `reviewer`
/// when its instruction reads like a check or audit, and `planner` otherwise.
pub fn auto_role_for(workspace_mode: WorkspaceMode, task: &str) -> &'static RoleTemplate {
    match workspace_mode {
        WorkspaceMode::IsolatedWrite => &EXECUTOR,
        WorkspaceMode::ReadOnly => {
            if task_reads_like_review(task) {
                &REVIEWER
            } else {
                &PLANNER
            }
        }
    }
}

/// The system section a role child gets. Kept short: the role's duty and acceptance plus the
/// rule that gaps go back to the parent.
pub fn role_section(template: &RoleTemplate) -> String {
    format!(
        " You are the {} role ({}): {}. Acceptance: {}. If something you need is missing, \
         ambiguous, or outside your part, do not ask the user and do not guess: state it plainly \
         in your result and let the parent decide.",
        template.name, template.kind, template.duty, template.acceptance
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn automatic_role_assignment_is_deterministic() {
        assert_eq!(
            auto_role_for(WorkspaceMode::IsolatedWrite, "explain the code").id,
            "executor"
        );
        assert_eq!(
            auto_role_for(WorkspaceMode::ReadOnly, "read the notes and summarise them").id,
            "planner"
        );
        assert_eq!(
            auto_role_for(
                WorkspaceMode::ReadOnly,
                "review the patch for counterexamples"
            )
            .id,
            "reviewer"
        );
        assert_eq!(
            auto_role_for(WorkspaceMode::ReadOnly, "审核这份改动").id,
            "reviewer"
        );
    }

    #[test]
    fn the_coordinator_is_not_a_dispatchable_child() {
        assert!(builtin_role("coordinator").is_some());
        assert!(!DISPATCHABLE_ROLES
            .iter()
            .any(|template| template.id == "coordinator"));
        assert!(builtin_role("custom:chinese").is_none());
    }

    #[test]
    fn read_only_roles_state_their_tool_boundary_and_reportable_gaps() {
        for id in ["planner", "reviewer"] {
            let template = builtin_role(id).expect("built-in role");
            let section = role_section(template);
            assert!(
                section.contains("read-only role")
                    && section.contains("can only read files and records")
                    && section.contains("exec.run are unavailable")
                    && section.contains("do not try to run commands"),
                "{id} must state its read-only boundary: {section}"
            );
            assert!(
                section.contains("listed as a gap for the main model to verify")
                    && section.contains("instead of retrying commands or spinning"),
                "{id} must say where command-dependent gaps go: {section}"
            );
        }
        let executor = role_section(builtin_role("executor").expect("built-in role"));
        assert!(
            !executor.contains("read-only role") && !executor.contains("exec.run"),
            "executor keeps its write-capable role text: {executor}"
        );
        let reviewer = role_section(builtin_role("reviewer").expect("built-in role"));
        for needle in [
            "adversarial reviewer",
            "Try to disprove that the assigned work meets its goal",
            "including failures the author's checks could miss",
            "distinguish observed failures from unverified concerns",
            "say when no material issue was found",
        ] {
            assert!(
                reviewer.contains(needle),
                "the reviewer role must carry the adversarial duty ({needle:?}): {reviewer}"
            );
        }
    }
}
