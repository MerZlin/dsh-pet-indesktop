//! Merging child results: the parent commits serially, and a conflict never overwrites anything
//! (§16.3 "merge").
//!
//! The five cases are the whole specification, and they are all decided by comparing digests —
//! no timestamps, no "who finished last", no trust in the child's own claim that it is safe to
//! apply:
//!
//! | case | decision |
//! |---|---|
//! | one child changed a path, the parent did not touch it since the base | apply the child's version |
//! | two or more children changed it and their `afterSha` are equal | apply, and record **every** source |
//! | two or more children changed it and their `afterSha` differ | **conflict**: both candidates plus their refs |
//! | the parent moved the path since the base (pre-image mismatch) | **conflict (stale base)**: the parent's version is kept |
//! | one child deleted a path another child (or the parent) modified | **conflict** |
//!
//! A conflict is a *result*, not an exception: [`MergeOutcome::Conflict`] carries the candidates
//! and the references that prove them, so the model can re-plan inside its budget or the user can
//! choose. What it never does is pick a winner by writing order.
//!
//! The second half of the file answers a different question: **may this plan still land?** Path
//! containment (`merge_path`), the digests of the parent's pre-images and of the children's
//! sources, plan ownership and the rollback of a commit that died half way. `tasks::service`
//! decides *when* those run and what a refusal reports; the judgment itself lives here, beside the
//! cases it judges.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::tasks::model::{ChangeKind, ChangedPath, ResultKind, TaskId, VerificationState};

/// One child's claim on the workspace.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ChildMergeInput {
    pub task_id: TaskId,
    pub result_ref: String,
    /// The digest of the tree the child started from.
    pub base_digest: String,
    pub changed: Vec<ChangedPath>,
    pub kind: ResultKind,
    pub verification_state: VerificationState,
}

/// What the parent itself did to the workspace since the base.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ParentChanges {
    pub base_digest: String,
    pub changed: Vec<ChangedPath>,
}

/// Why two claims could not be combined.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConflictKind {
    /// Two children produced different content for the same path.
    DivergentContent,
    /// The parent moved the path after the child's base: the child's pre-image is stale.
    StaleBase,
    /// One side deleted what the other side changed.
    DeleteVsModify,
}

impl ConflictKind {
    pub fn as_str(self) -> &'static str {
        match self {
            ConflictKind::DivergentContent => "divergent_content",
            ConflictKind::StaleBase => "stale_base",
            ConflictKind::DeleteVsModify => "delete_vs_modify",
        }
    }
}

/// One version on offer, with the reference that proves where it came from.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Candidate {
    /// The child's task id, or `"parent"` when the candidate is the parent's own version.
    pub source: String,
    pub result_ref: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub after_sha: Option<String>,
    pub kind: ChangeKind,
    pub verification_state: VerificationState,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Conflict {
    pub path: String,
    pub kind: ConflictKind,
    pub candidates: Vec<Candidate>,
    /// The `resultRef` of every input that took part, so the model or the user can re-read them.
    pub evidence_refs: Vec<String>,
    pub note: String,
}

/// What the parent should do with one path.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", tag = "kind")]
pub enum MergeOutcome {
    /// Take this version. `sources` has one entry, or several when the children agreed
    /// byte-for-byte — agreement is recorded, not collapsed into "somebody's".
    Applied {
        path: String,
        #[serde(skip_serializing_if = "Option::is_none", default)]
        after_sha: Option<String>,
        change: ChangeKind,
        sources: Vec<TaskId>,
    },
    Conflict(Conflict),
}

impl MergeOutcome {
    pub fn path(&self) -> &str {
        match self {
            MergeOutcome::Applied { path, .. } => path,
            MergeOutcome::Conflict(conflict) => &conflict.path,
        }
    }

    pub fn is_conflict(&self) -> bool {
        matches!(self, MergeOutcome::Conflict(_))
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MergePlan {
    pub base_digest: String,
    pub outcomes: Vec<MergeOutcome>,
}

impl MergePlan {
    pub fn applied(&self) -> Vec<&MergeOutcome> {
        self.outcomes.iter().filter(|o| !o.is_conflict()).collect()
    }

    pub fn conflicts(&self) -> Vec<&Conflict> {
        self.outcomes
            .iter()
            .filter_map(|outcome| match outcome {
                MergeOutcome::Conflict(conflict) => Some(conflict),
                _ => None,
            })
            .collect()
    }

    /// The kind the parent records for its own merge step: a conflict is a structured result,
    /// and it stops the parent from claiming the merge committed.
    pub fn result_kind(&self) -> ResultKind {
        if self.outcomes.iter().any(MergeOutcome::is_conflict) {
            ResultKind::Conflict
        } else {
            ResultKind::Committed
        }
    }
}

/// Decides what to do with every path any input touched.
/// The **pure** identity of a merge proposal (F3B C3, §14.4).
///
/// It is a digest of the inputs and of nothing else: which child result (task id + revision),
/// what base it started from, which paths it claims, and what the parent itself changed. No
/// bytes, no workspace state, no clock, no pid.
///
/// Why that matters: a frozen proposal used to live only in memory, so a parent turn's state
/// being reclaimed (or the process restarting) lost the right to commit work that was already
/// on disk. With a pure digest the proposal can be **recomputed** from the durable result rows
/// and the current workspace, and the recomputation is provably the same proposal — the caller
/// holds a digest, and that digest is the whole identity of the plan.
pub fn plan_digest(
    identity: &pet_kernel::Identity,
    inputs: &[crate::tasks::model::TaskResult],
    parent_changes: &[crate::tasks::model::ChangedPath],
) -> Result<String, String> {
    let mut inputs = inputs.to_vec();
    // Deterministic order: the same set of results must produce the same bytes whatever order
    // the rows came back in.
    inputs.sort_by(|left, right| {
        left.task_id
            .cmp(&right.task_id)
            .then(left.result_revision.cmp(&right.result_revision))
    });
    let described: Vec<serde_json::Value> = inputs
        .iter()
        .map(|input| {
            let mut changed = input.changed_paths.clone();
            changed.sort_by(|left, right| left.path.cmp(&right.path));
            serde_json::json!({
                "taskId": input.task_id,
                "resultRevision": input.result_revision,
                "baseDigest": input.base_digest,
                "kind": input.kind.as_str(),
                "verificationState": input.verification_state.as_str(),
                "changedPaths": changed,
            })
        })
        .collect();
    let mut parent_changes = parent_changes.to_vec();
    parent_changes.sort_by(|left, right| left.path.cmp(&right.path));
    pet_kernel::canonical::payload_digest(&serde_json::json!({
        "kind": "merge-plan/v1",
        "parent": {
            "profileId": identity.profile_id,
            "sessionId": identity.session_id,
            "branchId": identity.branch_id,
            "turnId": identity.turn_id,
        },
        "inputs": described,
        "parentChanges": parent_changes,
    }))
    .map_err(|error| error.to_string())
}

pub fn plan_merge(children: &[ChildMergeInput], parent: &ParentChanges) -> MergePlan {
    // path → (child task id, change), in a deterministic order.
    let mut claims: BTreeMap<String, Vec<(TaskId, ChangedPath)>> = BTreeMap::new();
    for child in children {
        // A child that failed, was cancelled, or whose effect state is unknown contributes no
        // claims. Its summary still reaches the parent; its half-finished writes do not.
        if matches!(
            child.kind,
            ResultKind::Failed | ResultKind::Cancelled | ResultKind::Unknown
        ) {
            continue;
        }
        for change in &child.changed {
            claims
                .entry(change.path.clone())
                .or_default()
                .push((child.task_id.clone(), change.clone()));
        }
    }
    let parent_changes: BTreeMap<String, ChangedPath> = parent
        .changed
        .iter()
        .map(|change| (change.path.clone(), change.clone()))
        .collect();

    let mut paths: Vec<String> = claims.keys().cloned().collect();
    for path in parent_changes.keys() {
        if !claims.contains_key(path) {
            paths.push(path.clone());
        }
    }
    paths.sort();

    let mut outcomes = Vec::new();
    for path in paths {
        let child_claims = claims.get(&path).cloned().unwrap_or_default();
        let parent_change = parent_changes.get(&path).cloned();
        outcomes.push(decide(
            children,
            &path,
            &child_claims,
            parent_change.as_ref(),
        ));
    }
    MergePlan {
        base_digest: parent.base_digest.clone(),
        outcomes,
    }
}

fn decide(
    children: &[ChildMergeInput],
    path: &str,
    claims: &[(TaskId, ChangedPath)],
    parent_change: Option<&ChangedPath>,
) -> MergeOutcome {
    let candidate_for = |task_id: &str, change: &ChangedPath| -> Candidate {
        let child = children.iter().find(|child| child.task_id == task_id);
        Candidate {
            source: task_id.to_string(),
            result_ref: child
                .map(|child| child.result_ref.clone())
                .unwrap_or_default(),
            after_sha: change.after_sha.clone(),
            kind: change.kind,
            verification_state: child
                .map(|child| child.verification_state)
                .unwrap_or(VerificationState::Unverified),
        }
    };
    let parent_candidate = |change: &ChangedPath| -> Candidate {
        Candidate {
            source: "parent".to_string(),
            result_ref: format!("parent:{}", path),
            after_sha: change.after_sha.clone(),
            kind: change.kind,
            verification_state: VerificationState::Unverified,
        }
    };
    let evidence = |claims: &[(TaskId, ChangedPath)]| -> Vec<String> {
        let mut refs: Vec<String> = claims
            .iter()
            .filter_map(|(task_id, _)| {
                children
                    .iter()
                    .find(|child| &child.task_id == task_id)
                    .map(|child| child.result_ref.clone())
            })
            .collect();
        refs.sort();
        refs.dedup();
        refs
    };

    // Case 5 first: a deletion next to a modification is never resolvable by digest equality,
    // and it must not fall through to "the last writer wins".
    let deletes = claims
        .iter()
        .any(|(_, change)| change.kind == ChangeKind::Deleted);
    let modifies = claims
        .iter()
        .any(|(_, change)| change.kind != ChangeKind::Deleted);
    if deletes && (modifies || parent_change.is_some()) {
        let mut candidates: Vec<Candidate> = claims
            .iter()
            .map(|(task_id, change)| candidate_for(task_id, change))
            .collect();
        if let Some(change) = parent_change {
            candidates.push(parent_candidate(change));
        }
        return MergeOutcome::Conflict(Conflict {
            path: path.to_string(),
            kind: ConflictKind::DeleteVsModify,
            candidates,
            evidence_refs: evidence(claims),
            note: "one side deletes what the other side changes; nothing is applied".to_string(),
        });
    }

    // Case 4: the parent moved this path since the base. The child's pre-image is stale, so its
    // version cannot be applied over the parent's — the parent's own work is kept.
    if let Some(change) = parent_change {
        if !claims.is_empty() {
            let mut candidates = vec![parent_candidate(change)];
            candidates.extend(
                claims
                    .iter()
                    .map(|(task_id, change)| candidate_for(task_id, change)),
            );
            return MergeOutcome::Conflict(Conflict {
                path: path.to_string(),
                kind: ConflictKind::StaleBase,
                candidates,
                evidence_refs: evidence(claims),
                note: "the parent changed this path after the child's base; the parent's version \
                       is kept and the child's proposal is offered as a candidate"
                    .to_string(),
            });
        }
        // Only the parent touched it: that is not a merge decision at all.
        return MergeOutcome::Applied {
            path: path.to_string(),
            after_sha: change.after_sha.clone(),
            change: change.kind,
            sources: vec!["parent".to_string()],
        };
    }

    // Cases 1 and 3: one child, or several that agree byte-for-byte.
    let after_shas: Vec<Option<String>> = claims
        .iter()
        .map(|(_, change)| change.after_sha.clone())
        .collect();
    let first = after_shas.first().cloned().flatten();
    let agree = after_shas
        .iter()
        .all(|sha| sha.as_deref() == first.as_deref());
    if agree {
        let mut sources: Vec<TaskId> = claims.iter().map(|(task_id, _)| task_id.clone()).collect();
        sources.sort();
        return MergeOutcome::Applied {
            path: path.to_string(),
            after_sha: first,
            change: claims
                .first()
                .map(|(_, change)| change.kind)
                .unwrap_or(ChangeKind::Modified),
            sources,
        };
    }
    // Case 3: divergent content.
    let candidates: Vec<Candidate> = claims
        .iter()
        .map(|(task_id, change)| candidate_for(task_id, change))
        .collect();
    MergeOutcome::Conflict(Conflict {
        path: path.to_string(),
        kind: ConflictKind::DivergentContent,
        candidates,
        evidence_refs: evidence(claims),
        note: "two children produced different content for this path; both versions and their \
               references are offered, and neither is applied"
            .to_string(),
    })
}

/// What actually reached the live workspace.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct MergeApplied {
    pub written: Vec<String>,
    pub deleted: Vec<String>,
    pub skipped_conflicts: Vec<String>,
    /// Paths the plan wanted to apply but the source could not provide (a child's snapshot was
    /// already gone, or it never wrote the file). Reported, never silently dropped.
    pub missing_sources: Vec<String>,
}

/// Commits a plan to the live workspace, serially, from the children's snapshot directories.
///
/// Only [`MergeOutcome::Applied`] outcomes move bytes. A conflict leaves the live file exactly
/// as the parent left it — which is the property the tests check by reading the file back.
pub fn apply_merge(
    plan: &MergePlan,
    live_root: &Path,
    child_roots: &BTreeMap<TaskId, PathBuf>,
) -> MergeApplied {
    let mut applied = MergeApplied::default();
    for outcome in &plan.outcomes {
        match outcome {
            MergeOutcome::Conflict(conflict) => {
                applied.skipped_conflicts.push(conflict.path.clone());
            }
            MergeOutcome::Applied {
                path,
                change,
                sources,
                ..
            } => {
                let destination = live_root.join(path);
                if *change == ChangeKind::Deleted {
                    let _ = std::fs::remove_file(&destination);
                    applied.deleted.push(path.clone());
                    continue;
                }
                // The first source that actually has the file. Agreement on the digest means
                // any of them is the same bytes.
                let mut copied = false;
                for source in sources {
                    let Some(root) = child_roots.get(source) else {
                        if source == "parent" {
                            copied = true;
                        }
                        continue;
                    };
                    let from = root.join(path);
                    if !from.is_file() {
                        continue;
                    }
                    if let Some(parent) = destination.parent() {
                        let _ = std::fs::create_dir_all(parent);
                    }
                    match std::fs::copy(&from, &destination) {
                        Ok(_) => {
                            copied = true;
                            break;
                        }
                        Err(_) => continue,
                    }
                }
                if copied {
                    applied.written.push(path.clone());
                } else {
                    applied.missing_sources.push(path.clone());
                }
            }
        }
    }
    application_summary(&mut applied);
    applied
}

fn application_summary(applied: &mut MergeApplied) {
    applied.written.sort();
    applied.written.dedup();
    applied.deleted.sort();
    applied.deleted.dedup();
    applied.skipped_conflicts.sort();
    applied.skipped_conflicts.dedup();
    applied.missing_sources.sort();
    applied.missing_sources.dedup();
}

/// A plan frozen at `prepare_merge`: the digest that identifies it, the parent's bytes and the
/// children's sources as they were at that moment, and the owner that may commit it.
///
/// The captures are what make a commit checkable: `before` is the parent's pre-image per path,
/// `bytes` is what will be written, `sources` is where each child's version came from and what it
/// digested to. Nothing here is recomputed at commit time — that is the point.
#[derive(Clone)]
pub(super) struct FrozenMerge {
    pub(super) owner: pet_kernel::Identity,
    pub(super) digest: String,
    pub(super) plan: MergePlan,
    pub(super) inputs: Vec<crate::tasks::model::TaskResult>,
    pub(super) before: BTreeMap<String, Option<String>>,
    pub(super) bytes: BTreeMap<String, Vec<u8>>,
    pub(super) sources: BTreeMap<String, (PathBuf, String)>,
}

/// Resolves a path from a child's change list inside `root`, refusing anything that could leave
/// it: an absolute path, `..` (any component that is not a plain name), a symlink, and on Windows
/// a reparse point. Every write and every pre-image read goes through this.
pub(super) fn merge_path(root: &Path, path: &str) -> Result<PathBuf, String> {
    if Path::new(path).is_absolute()
        || Path::new(path)
            .components()
            .any(|part| !matches!(part, std::path::Component::Normal(_)))
    {
        return Err(format!("invalid merge path {path}"));
    }
    let mut current = root.to_path_buf();
    for part in Path::new(path).components() {
        current.push(part);
        match std::fs::symlink_metadata(&current) {
            Ok(meta) => {
                #[cfg(windows)]
                {
                    use std::os::windows::fs::MetadataExt;
                    if meta.file_attributes() & 0x400 != 0 {
                        return Err("merge path is a reparse point".into());
                    }
                }
                if meta.file_type().is_symlink() {
                    return Err("merge path is a link".into());
                }
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(format!("merge path unreadable: {error}")),
        }
    }
    Ok(current)
}

/// One file this commit changed, with the bytes that were there before it.
///
/// The pre-image is captured at the moment the file is written, from the same read that
/// verifies the parent has not moved: it is the only copy of "what this file was", and a
/// commit that later fails on its second file has no other way to put the first one back.
#[derive(Clone, Debug)]
pub(super) struct MergeWrite {
    pub(super) path: String,
    pub(super) destination: PathBuf,
    /// `None` means the file did not exist before this commit, so undoing it means removing it.
    pub(super) before_bytes: Option<Vec<u8>>,
    pub(super) before_digest: Option<String>,
}

/// What undoing a failed commit achieved, per file, with the digest read back afterwards.
#[derive(Clone, Debug, Default)]
pub(super) struct MergeRollback {
    pub(super) restored: Vec<serde_json::Value>,
    pub(super) failed: Vec<serde_json::Value>,
}

impl MergeRollback {
    /// Every file this commit touched is back at its pre-merge bytes. Only this answer allows
    /// the failure to be reported as an ordinary failure: anything less is an unknown state.
    pub(super) fn complete(&self) -> bool {
        self.failed.is_empty()
    }

    pub(super) fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "restoredCount": self.restored.len(),
            "failedCount": self.failed.len(),
            "restored": self.restored,
            "failed": self.failed,
        })
    }
}

/// Puts the files this commit already changed back the way they were, newest first.
///
/// A digest is read back for every file afterwards: "put back" is a claim, and the only
/// evidence for it is the bytes on disk now matching the pre-merge digest the plan froze.
/// A file that cannot be put back is named with what is actually there — that is the fact a
/// caller has to report as unknown, not as a plain failure.
pub(super) fn roll_back_merge(applied: &[MergeWrite]) -> MergeRollback {
    let mut report = MergeRollback::default();
    for item in applied.iter().rev() {
        let undo = match &item.before_bytes {
            Some(bytes) => pet_tools::write_atomically(&item.destination, bytes)
                .map_err(|error| error.to_string()),
            // Absent before: the publish created it, so undoing it is removing it. A file that
            // is already gone is the state we wanted, not a failure.
            None => match std::fs::remove_file(&item.destination) {
                Ok(()) => Ok(()),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
                Err(error) => Err(error.to_string()),
            },
        };
        let observed = merge_sha(&item.destination).unwrap_or(None);
        let restored = undo.is_ok() && observed == item.before_digest;
        let row = serde_json::json!({
            "path": item.path,
            "before": item.before_digest,
            "observed": observed,
        });
        if restored {
            report.restored.push(row);
        } else {
            let mut row = row;
            row["error"] = serde_json::json!(undo.err().unwrap_or_else(|| {
                "the file did not come back to its pre-merge digest".to_string()
            }));
            report.failed.push(row);
        }
    }
    report
}

/// The digest of a path, with "absent" and "unreadable" told apart: `Ok(None)` is a path that is
/// not there (a legitimate pre-image for a created file), `Err` is a path nobody can vouch for.
pub(super) fn merge_sha(path: &Path) -> Result<Option<String>, String> {
    match std::fs::read(path) {
        Ok(bytes) => Ok(Some(pet_kernel::canonical::sha256_digest(&bytes))),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(format!("merge preimage unreadable: {error}")),
    }
}

/// Is this the parent turn that froze the plan, and is the plan the one it was shown?
pub(super) fn check_merge_owner(
    plan: &FrozenMerge,
    identity: &pet_kernel::Identity,
    digest: &str,
) -> Result<(), String> {
    if plan.digest != digest
        || plan.owner.profile_id != identity.profile_id
        || plan.owner.session_id != identity.session_id
        || plan.owner.branch_id != identity.branch_id
        || plan.owner.turn_id != identity.turn_id
    {
        return Err("frozen merge digest or parent identity mismatch".into());
    }
    Ok(())
}

/// What a **rebuilt** proposal has to prove before it may be committed or shown as current.
///
/// The frozen path compares the parent's bytes against the shas captured when the plan was
/// prepared. A rebuilt plan has no such capture — it *is* today's tree — so the equivalent
/// question is the child's own: "is the parent still what this child started from, and is every
/// result still unclaimed?" A parent that moved in between is not a merge error to swallow; it
/// is work the model has to look at again.
pub(super) fn recheck_rebuilt(plan: &FrozenMerge) -> Result<(), String> {
    for input in &plan.inputs {
        for change in &input.changed_paths {
            let current = plan.before.get(&change.path).cloned().flatten();
            if current != change.before_sha {
                return Err(format!(
                    "{path}: the parent changed after this child started; recheck the merge before committing it (child base {change:?})",
                    path = change.path
                ));
            }
        }
    }
    Ok(())
}

/// The owner/digest check, with the **rebuilt** case explained when it fails.
///
/// A rebuilt proposal is recomputed from today's inputs, and the parent's own changes are one of
/// those inputs. So when the parent moved after the child started, the recomputation is a
/// *different* proposal — the honest answer is not "wrong digest" but "the parent changed; the
/// merge has to be rechecked and reviewed", and that is what this says.
pub(super) fn check_owner_any(
    plan: &FrozenMerge,
    identity: &pet_kernel::Identity,
    digest: &str,
    rebuilt: bool,
) -> Result<(), String> {
    if !rebuilt {
        return check_merge_owner(plan, identity, digest);
    }
    if plan.owner.profile_id != identity.profile_id
        || plan.owner.session_id != identity.session_id
        || plan.owner.branch_id != identity.branch_id
        || plan.owner.turn_id != identity.turn_id
    {
        return Err("this merge belongs to another parent turn".into());
    }
    if plan.digest == digest {
        return recheck_rebuilt(plan);
    }
    let conflicts: Vec<String> = plan
        .plan
        .conflicts()
        .iter()
        .map(|conflict| format!("{conflict:?}"))
        .collect();
    if !conflicts.is_empty() {
        return Err(format!(
            "the parent changed after this child started ({} path(s) now conflict); recheck the merge and review the candidates before committing",
            conflicts.len()
        ));
    }
    Err(
        "the merge proposal cannot be rebuilt to the same plan: its inputs changed (the child results or the parent's tree); recheck the merge before committing"
            .into(),
    )
}

/// Is the frozen plan still the plan of today's tree and children?
///
/// Three questions, in this order: is every path still at the digest the plan captured, is every
/// child source still the bytes it digested to, and is every input result still the same
/// revision and still unclaimed. The first one failing is what stops a commit over a parent that
/// moved; the third is what stops merging work that is already in the tree.
pub(super) fn recheck_frozen(
    state: &crate::tasks::service::ParentState,
    plan: &FrozenMerge,
) -> Result<(), String> {
    for (path, sha) in &plan.before {
        if merge_sha(&merge_path(&state.workspace_root, path)?)? != *sha {
            return Err(format!("{path}: stale parent preimage"));
        }
    }
    for (source, sha) in plan.sources.values() {
        if merge_sha(source)?.as_ref() != Some(sha) {
            return Err("child source changed after plan freeze".into());
        }
    }
    for input in &plan.inputs {
        let slot = state.children.get(&input.task_id).ok_or("child missing")?;
        if slot.consumed
            || slot
                .state
                .result
                .as_ref()
                .map(|result| result.result_revision)
                != Some(input.result_revision)
        {
            return Err("child result revision changed or consumed".into());
        }
    }
    Ok(())
}

/// The frozen plan as the tools layer shows it: the digest, the paths it covers and the conflicts
/// that keep it from committing.
pub(super) fn merge_proposal_of(
    plan: &FrozenMerge,
    root: &Path,
) -> pet_tools::task_merge::MergeProposal {
    pet_tools::task_merge::MergeProposal {
        digest: plan.digest.clone(),
        paths: plan
            .before
            .keys()
            .map(|path| pet_kernel::paths::display_path(&root.join(path)))
            .collect(),
        conflicts: plan
            .plan
            .conflicts()
            .iter()
            .map(|conflict| serde_json::to_value(conflict).expect("conflict"))
            .collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn child(task: &str, changed: Vec<ChangedPath>) -> ChildMergeInput {
        ChildMergeInput {
            task_id: task.to_string(),
            result_ref: format!("result:{task}"),
            base_digest: "base".to_string(),
            changed,
            kind: ResultKind::Committed,
            verification_state: VerificationState::Unverified,
        }
    }

    fn parent(changed: Vec<ChangedPath>) -> ParentChanges {
        ParentChanges {
            base_digest: "base".to_string(),
            changed,
        }
    }

    #[test]
    fn one_child_and_an_untouched_parent_applies() {
        let plan = plan_merge(
            &[child(
                "task:a",
                vec![ChangedPath::added("notes.md", "sha1")],
            )],
            &parent(vec![]),
        );
        assert_eq!(plan.result_kind(), ResultKind::Committed);
        match &plan.outcomes[0] {
            MergeOutcome::Applied { sources, .. } => assert_eq!(sources, &["task:a".to_string()]),
            other => panic!("expected an applied outcome, got {other:?}"),
        }
    }

    #[test]
    fn two_children_with_the_same_content_record_both_sources() {
        let plan = plan_merge(
            &[
                child("task:a", vec![ChangedPath::added("notes.md", "same")]),
                child("task:b", vec![ChangedPath::added("notes.md", "same")]),
            ],
            &parent(vec![]),
        );
        match &plan.outcomes[0] {
            MergeOutcome::Applied { sources, .. } => {
                assert_eq!(sources, &["task:a".to_string(), "task:b".to_string()])
            }
            other => panic!("expected an applied outcome, got {other:?}"),
        }
    }

    #[test]
    fn divergent_content_is_a_conflict_with_both_candidates() {
        let plan = plan_merge(
            &[
                child("task:a", vec![ChangedPath::added("notes.md", "aaa")]),
                child("task:b", vec![ChangedPath::added("notes.md", "bbb")]),
            ],
            &parent(vec![]),
        );
        assert_eq!(plan.result_kind(), ResultKind::Conflict);
        let conflict = plan.conflicts()[0];
        assert_eq!(conflict.kind, ConflictKind::DivergentContent);
        assert_eq!(conflict.candidates.len(), 2);
        assert_eq!(conflict.evidence_refs.len(), 2);
    }

    #[test]
    fn a_parent_change_since_the_base_keeps_the_parents_version() {
        let plan = plan_merge(
            &[child(
                "task:a",
                vec![ChangedPath::modified("a.txt", "base", "child")],
            )],
            &parent(vec![ChangedPath::modified("a.txt", "base", "parent")]),
        );
        assert_eq!(plan.conflicts()[0].kind, ConflictKind::StaleBase);
        assert!(plan.applied().is_empty());
    }

    #[test]
    fn a_delete_next_to_a_modify_is_a_conflict() {
        let plan = plan_merge(
            &[
                child("task:a", vec![ChangedPath::deleted("a.txt", "base")]),
                child(
                    "task:b",
                    vec![ChangedPath::modified("a.txt", "base", "bbb")],
                ),
            ],
            &parent(vec![]),
        );
        assert_eq!(plan.conflicts()[0].kind, ConflictKind::DeleteVsModify);
    }

    #[test]
    fn a_failed_child_contributes_no_claims() {
        let mut failed = child("task:a", vec![ChangedPath::added("notes.md", "aaa")]);
        failed.kind = ResultKind::Failed;
        let plan = plan_merge(&[failed], &parent(vec![]));
        assert!(plan.outcomes.is_empty());
    }
}
