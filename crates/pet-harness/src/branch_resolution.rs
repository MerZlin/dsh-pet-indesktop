//! Shared session-branch resolution for operations that may omit `branchId`.
//!
//! `session.compact` and `session.sideQuestion` both accept an optional branch. Neither may
//! silently pick one of several branches: an explicit `branchId` wins; otherwise the
//! session's current history head decides. The head is read from the store for every branch
//! that has local events, so a fork declaration whose new head has no local events yet (for
//! example A → recall/fork B before B writes anything) still resolves to B. A session with
//! one head resolves to it, a session whose branches resolve to several distinct heads is
//! refused with `-32602` + `data.reason = "branch_required"`, and a session with no history
//! returns `None` so each caller can apply its own empty/fresh-session semantics.
//!
//! An explicit branch is admitted by the same `current_history_head` rule the compact path
//! enforces after resolving it: the named branch must still be the active history head.
//! In addition, a branch that has never existed may not be created merely by naming it —
//! only the default `branch:main` on a session with no branches yet, a branch that already
//! has events, or a fork declaration (including one with no local events) is admissible.

use std::collections::BTreeSet;

use serde_json::json;

use pet_rpc::{RpcCode, RpcFault};

use crate::Harness;

/// The default branch a fresh session uses before any branch has durable history.
pub(crate) const DEFAULT_BRANCH: &str = "branch:main";

/// The branch ids that currently have event rows in this session, sorted and deduplicated.
fn session_branches(harness: &Harness, session_id: &str) -> Result<Vec<String>, RpcFault> {
    let profile_id = &harness.inner.config.profile_id;
    let backend_id = &harness.inner.config.backend_id;
    let mut branches: Vec<String> = Vec::new();
    let mut after = Some((session_id.to_string(), String::new()));
    loop {
        let rows = harness
            .inner
            .store
            .list_sessions(
                profile_id,
                backend_id,
                after
                    .as_ref()
                    .map(|(session, branch)| (session.as_str(), branch.as_str())),
                200,
            )
            .map_err(crate::store_error)?;
        if rows.is_empty() {
            break;
        }
        let count = rows.len();
        let mut past_session = false;
        for row in &rows {
            if row.session_id == session_id {
                branches.push(row.branch_id.clone());
            } else if row.session_id.as_str() > session_id {
                past_session = true;
                break;
            }
            after = Some((row.session_id.clone(), row.branch_id.clone()));
        }
        if past_session || count < 200 {
            break;
        }
    }
    branches.sort();
    branches.dedup();
    Ok(branches)
}

fn branch_identity(harness: &Harness, session_id: &str, branch_id: &str) -> pet_kernel::Identity {
    let mut identity = harness.instance_identity();
    identity.session_id = session_id.to_string();
    identity.branch_id = branch_id.to_string();
    identity.turn_id = None;
    identity.request_id = None;
    identity.operation_id = None;
    identity
}

fn branch_not_found_fault(session_id: &str, branch_id: &str, purpose: &str) -> RpcFault {
    RpcFault::new(
        RpcCode::InvalidParams,
        format!(
            "branch {branch_id} does not exist for this session; name an existing branchId to \
             {purpose}"
        ),
    )
    .with_data(json!({
        "reason": "branch_not_found",
        "sessionId": session_id,
        "branchId": branch_id,
    }))
}

fn branch_changed_fault(session_id: &str, branch_id: &str, current_head: Option<&str>) -> RpcFault {
    let detail = format!(
        "branch {branch_id} is no longer the active history head (current head: {})",
        current_head.unwrap_or("<none>")
    );
    RpcFault::new(
        RpcCode::ProtocolViolation,
        format!("side question branch is stale: {detail}"),
    )
    .with_data(json!({
        "reason": "branch_changed",
        "stale": true,
        "sessionId": session_id,
        "branchId": branch_id,
        "detail": detail,
    }))
}

/// Admits an explicitly named branch: it must exist (or be the default main of a session
/// with no branches yet) and must still be the session's current history head.
fn admit_explicit_branch(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    branches: &[String],
    purpose: &str,
) -> Result<(), RpcFault> {
    let listed = branches.iter().any(|branch| branch == branch_id);
    let declared = if listed {
        true
    } else {
        harness
            .inner
            .store
            .branch_fork(session_id, branch_id)
            .map_err(crate::store_error)?
            .is_some()
    };
    let fresh_default = branches.is_empty() && branch_id == DEFAULT_BRANCH;
    if !listed && !declared && !fresh_default {
        return Err(branch_not_found_fault(session_id, branch_id, purpose));
    }
    let identity = branch_identity(harness, session_id, branch_id);
    let head = harness
        .inner
        .store
        .current_history_head(&identity)
        .map_err(crate::store_error)?;
    if head.as_deref() != Some(branch_id) {
        return Err(branch_changed_fault(session_id, branch_id, head.as_deref()));
    }
    Ok(())
}

/// Resolves the branch an operation is about without silently picking one of several.
///
/// `purpose` completes the refusal sentence ("name branchId to {purpose}") so each caller
/// keeps its own wording while the lookup itself exists once.
pub(crate) fn resolve_branch(
    harness: &Harness,
    session_id: &str,
    branch_id: Option<&str>,
    purpose: &str,
) -> Result<Option<String>, RpcFault> {
    let branches = session_branches(harness, session_id)?;
    if let Some(branch) = branch_id {
        admit_explicit_branch(harness, session_id, branch, &branches, purpose)?;
        return Ok(Some(branch.to_string()));
    }
    if branches.is_empty() {
        return Ok(None);
    }

    // The head, not the event branch, names the branch that is current: a recall/fork
    // declaration lives on the parent branch and points at a child that may not have
    // written any event of its own yet.
    let mut heads: BTreeSet<String> = BTreeSet::new();
    for branch in &branches {
        let identity = branch_identity(harness, session_id, branch);
        let head = harness
            .inner
            .store
            .current_history_head(&identity)
            .map_err(crate::store_error)?
            .unwrap_or_else(|| branch.clone());
        heads.insert(head);
    }
    if heads.len() == 1 {
        return Ok(heads.into_iter().next());
    }
    let mut listed: BTreeSet<String> = branches.into_iter().collect();
    listed.extend(heads);
    Err(RpcFault::new(
        RpcCode::InvalidParams,
        format!("this session has more than one branch; name branchId to {purpose}"),
    )
    .with_data(json!({
        "reason": "branch_required",
        "sessionId": session_id,
        "branches": listed.into_iter().collect::<Vec<_>>(),
    })))
}
