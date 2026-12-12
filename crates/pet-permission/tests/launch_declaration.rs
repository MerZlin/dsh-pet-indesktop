//! The launch channel the host product speaks through (F01).
//!
//! The product's settings page has three switches ("may use tools" / "may write" /
//! "may run commands"). A `serve` process reads its policy once, at start, so the only
//! moment the product can state them is the launch itself — environment, because the
//! harness's argv belongs to the operator.
//!
//! `src/lib.rs::tests` pins the evaluation (a switched-off capability is a layer-A deny
//! that no mode, approval or opt-in can lift). What this file pins is the *plumbing*: the
//! declaration arrives as an **argument** (`for_workspace_with_declaration`), the defaults
//! constructor takes none and reads no environment of its own, and an unreadable
//! declaration fails closed.
//!
//! No case here touches the environment. The one read lives in the process that was actually
//! launched (`pet-harness`'s `main.rs`), so every case states its declaration explicitly and
//! they can run in parallel with each other.

use pet_kernel::event::{Decision, EffectClass, RiskLevel};
use pet_kernel::ports::{
    ApprovalRequirement, PermissionMode, PermissionOutcome, PermissionRequest, PreparedCall,
    TargetObservation, ToolDescriptor,
};
use pet_kernel::{Identity, TargetKind, ToolTarget, VersionState};
use pet_permission::{evaluate, EvaluationInputs, PolicyConfig};

fn read_request() -> PermissionRequest {
    let target = "C:/work/notes/todo.txt";
    let arguments = serde_json::json!({ "path": target });
    let prepared = PreparedCall {
        operation_id: "operation:op1".to_string(),
        tool_name: "fs.read".to_string(),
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
            object_identity: Some("vol:123/file:456".to_string()),
        }),
        exec: None,
        question: None,
    };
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
        descriptor: ToolDescriptor {
            name: "fs.read".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 1_048_576,
            approval_requirement: ApprovalRequirement::None,
            description: "read a file".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        },
        prepared,
        permission_revision: 1,
        interactive: true,
        ui_available: true,
        // The most permissive mode there is: it still must not lift a user's switch.
        mode: PermissionMode::Yolo,
    }
}

fn decide(config: &PolicyConfig) -> PermissionOutcome {
    let request = read_request();
    evaluate(&EvaluationInputs {
        request: &request,
        config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    })
}

/// The body of `PolicyConfig::for_workspace`, found by brace matching here rather than by
/// line numbers, so the gate below survives edits above or below it.
fn for_workspace_body(source: &str) -> &str {
    let start = source
        .find("pub fn for_workspace(")
        .expect("PolicyConfig::for_workspace exists");
    let open = start + source[start..].find('{').expect("a body follows it");
    let mut depth = 0usize;
    for (offset, character) in source[open..].char_indices() {
        match character {
            '{' => depth += 1,
            '}' => {
                depth -= 1;
                if depth == 0 {
                    return &source[open..open + offset];
                }
            }
            _ => {}
        }
    }
    panic!("for_workspace has no closing brace");
}

#[test]
fn the_defaults_constructor_takes_no_declaration_and_reads_no_environment() {
    // V9: the declaration is an argument. `for_workspace` is called from every test and from
    // the one launched process; reading the environment inside it would give each call site
    // its own answer to a question only the launch may answer, and whatever the test process
    // inherited would decide what the test measured.
    let body = for_workspace_body(include_str!("../src/lib.rs"));
    assert!(
        !body.contains("std::env"),
        "for_workspace must answer from its arguments only: {body}"
    );

    // The defaults constructor *is* the absent-declaration one, so no caller can lose the
    // declaration by picking the other spelling.
    let defaults = PolicyConfig::for_workspace("C:/work", 1);
    let explicit = PolicyConfig::for_workspace_with_declaration("C:/work", 1, None);
    assert!(defaults.disabled_capabilities.none_disabled());
    assert!(defaults.capability_declaration_error.is_none());
    assert_eq!(defaults, explicit);
    assert_eq!(decide(&defaults).decision, Decision::Allow);
}

#[test]
fn a_switched_off_capability_arrives_as_text_and_survives_the_most_permissive_mode() {
    let closed = PolicyConfig::for_workspace_with_declaration(
        "C:/work",
        1,
        Some(r#"{"tools": true, "write": false, "exec": false}"#),
    );
    assert!(closed.disabled_capabilities.tools);
    assert!(!closed.disabled_capabilities.write);
    assert!(closed.capability_declaration_error.is_none());
    let outcome = decide(&closed);
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|rule| rule == "HG-U-TOOLS"),
        "{outcome:?}"
    );
}

#[test]
fn an_unreadable_declaration_fails_closed_and_names_the_problem() {
    // A declaration this build cannot read fails closed instead of reopening the switches the
    // user closed.
    let unreadable =
        PolicyConfig::for_workspace_with_declaration("C:/work", 1, Some("{\"tools\": fal"));
    assert!(unreadable.capability_declaration_error.is_some());
    let outcome = decide(&unreadable);
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|rule| rule == "HG-U-UNREADABLE"),
        "{outcome:?}"
    );

    // The one state a `&str` argument cannot carry — a variable whose bytes are not UTF-8 — is
    // refused by whoever read it (`pet-harness`'s `launch_config`), and lands on the same
    // closed verdict. A blank declaration must never stand in for it.
    let mut not_text = PolicyConfig::for_workspace("C:/work", 1);
    not_text.refuse_declaration("the declaration is not valid UTF-8");
    assert!(not_text.capability_declaration_error.is_some());
    let outcome = decide(&not_text);
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert!(
        outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|rule| rule == "HG-U-UNREADABLE"),
        "{outcome:?}"
    );
}

#[test]
fn a_blank_declaration_is_nothing_narrowed() {
    // An empty variable is "the product narrowed nothing", not a broken declaration.
    let blank = PolicyConfig::for_workspace_with_declaration("C:/work", 1, Some("   "));
    assert!(blank.disabled_capabilities.none_disabled());
    assert!(blank.capability_declaration_error.is_none());
    assert_eq!(decide(&blank).decision, Decision::Allow);
}
