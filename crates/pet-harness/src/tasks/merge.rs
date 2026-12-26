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
use std::sync::{Arc, Mutex, OnceLock, Weak};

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

    // Case 5: a deletion next to a modification is never resolvable by digest equality, and it
    // must not fall through to "the last writer wins". Both sides deleting the same path is the
    // idempotent case, so a parent deletion only conflicts with a child modification, and a
    // parent modification only with a child deletion.
    let deletes = claims
        .iter()
        .any(|(_, change)| change.kind == ChangeKind::Deleted);
    let modifies = claims
        .iter()
        .any(|(_, change)| change.kind != ChangeKind::Deleted);
    let parent_deleted = parent_change.is_some_and(|change| {
        change.kind == ChangeKind::Deleted
            || (change.after_sha.is_none() && change.before_sha.is_some())
    });
    let delete_vs_modify = if parent_deleted {
        modifies
    } else if deletes {
        modifies || parent_change.is_some()
    } else {
        false
    };
    if delete_vs_modify {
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
    // version cannot be applied over the parent's — the parent's own work is kept. A parent
    // deletion agrees with the children's deletion idempotently instead.
    if let Some(change) = parent_change {
        if parent_deleted {
            let mut sources: Vec<TaskId> = if claims.is_empty() {
                vec!["parent".to_string()]
            } else {
                claims.iter().map(|(task_id, _)| task_id.clone()).collect()
            };
            if !claims.is_empty() {
                sources.sort();
            }
            return MergeOutcome::Applied {
                path: path.to_string(),
                after_sha: None,
                change: ChangeKind::Deleted,
                sources,
            };
        }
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

/// The physical identity of a path as text: the deepest existing ancestor canonicalized
/// (resolving junctions, symlinks and 8.3 short names), the missing tail appended, forward
/// slashes and no verbatim prefix. This is the same shape `pet_tools` records as a rewound
/// target's `normalized` path, so a credential recorded after a delete (when the file itself no
/// longer exists) still names the object the prepare step observed.
pub(super) fn physical_display_path(path: &Path) -> String {
    let mut tail: Vec<String> = Vec::new();
    let mut cursor = path.to_path_buf();
    loop {
        if let Ok(canonical) = cursor.canonicalize() {
            let mut resolved = pet_kernel::paths::strip_verbatim(&canonical.display().to_string());
            for segment in tail.iter().rev() {
                if !resolved.ends_with('/') {
                    resolved.push('/');
                }
                resolved.push_str(segment);
            }
            return resolved;
        }
        let Some(name) = cursor
            .file_name()
            .map(|name| name.to_string_lossy().to_string())
        else {
            break;
        };
        tail.push(name);
        match cursor.parent() {
            Some(parent) if parent != cursor => cursor = parent.to_path_buf(),
            _ => break,
        }
    }
    pet_kernel::paths::strip_verbatim(&path.display().to_string())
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
    /// What this commit actually left at the path: `Some` for the published bytes, `None` for a
    /// deletion. Rollback compares the current bytes against this before restoring anything.
    pub(super) after_digest: Option<String>,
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

    /// Files whose current bytes were neither the pre-merge nor the merge-published version:
    /// a third version appeared and was kept rather than overwritten.
    pub(super) fn conflicts(&self) -> usize {
        self.failed
            .iter()
            .filter(|row| row["conflict"].as_bool() == Some(true))
            .count()
    }

    pub(super) fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "restoredCount": self.restored.len(),
            "failedCount": self.failed.len(),
            "conflictCount": self.conflicts(),
            "restored": self.restored,
            "failed": self.failed,
        })
    }
}

fn rollback_row(item: &MergeWrite, observed: Option<String>) -> serde_json::Value {
    serde_json::json!({
        "path": item.path,
        "before": item.before_digest,
        "after": item.after_digest,
        "observed": observed,
    })
}

/// Puts the files this commit already changed back the way they were, newest first.
///
/// A digest is read back for every file afterwards: "put back" is a claim, and the only
/// evidence for it is the bytes on disk now matching the pre-merge digest the plan froze.
/// A file that cannot be put back is named with what is actually there — that is the fact a
/// caller has to report as unknown, not as a plain failure.
///
/// Before touching a file the current bytes are compared against both the pre-merge digest and
/// the digest this commit actually published. Only the commit's own version is restored: a
/// third version written after the merge is preserved and reported as a conflict, because
/// overwriting it would erase work this commit never owned.
fn rollback_seam(stage: &str, destination: &Path) -> String {
    format!(
        "tasks.merge.rollback.{stage}.{}",
        pet_kernel::paths::display_path(destination)
    )
}

pub(super) fn roll_back_merge(
    applied: &[MergeWrite],
    mut withdraw_after: impl FnMut(&MergeWrite) -> Result<(), String>,
) -> MergeRollback {
    let mut report = MergeRollback::default();
    for item in applied.iter().rev() {
        pet_kernel::failpoint::hit(&rollback_seam("before_restore", &item.destination));
        let current = match merge_sha(&item.destination) {
            Ok(current) => current,
            Err(error) => {
                let mut row = rollback_row(item, None);
                row["error"] = serde_json::json!(error);
                report.failed.push(row);
                continue;
            }
        };
        if current == item.before_digest {
            if let Err(error) = withdraw_after(item) {
                let mut row = rollback_row(item, current);
                row["error"] = serde_json::json!(format!(
                    "the rewind credential could not be withdrawn: {error}"
                ));
                report.failed.push(row);
                continue;
            }
            report.restored.push(rollback_row(item, current));
            continue;
        }
        if current != item.after_digest {
            let mut row = rollback_row(item, current);
            row["conflict"] = serde_json::json!(true);
            row["error"] = serde_json::json!(
                "the file changed after this merge wrote it; the third-party version was kept"
            );
            report.failed.push(row);
            continue;
        }
        // Withdraw the durable credential before the file is put back. A kill between these two
        // steps leaves the old bytes with no committed `after` (unknown, not a fake credential);
        // the reverse order would leave the restored base claiming the merged bytes.
        if let Err(error) = withdraw_after(item) {
            let mut row = rollback_row(item, current);
            row["error"] = serde_json::json!(format!(
                "the rewind credential could not be withdrawn: {error}"
            ));
            report.failed.push(row);
            continue;
        }
        pet_kernel::failpoint::hit(&rollback_seam(
            "after_check_before_restore",
            &item.destination,
        ));
        // Restore through the same conditional primitive as publish: the expected digest is the
        // version this commit actually published, checked again under the path lock/handle
        // constraint at the restore point. A third-party version that appeared after the check
        // above is preserved and reported as a conflict.
        let undo = conditional_publish_at(
            &item.destination,
            &item.path,
            item.after_digest.as_deref(),
            item.before_bytes.as_deref(),
            None,
        );
        pet_kernel::failpoint::hit(&rollback_seam(
            "after_restore_before_readback",
            &item.destination,
        ));
        let observed = match merge_sha(&item.destination) {
            Ok(observed) => observed,
            Err(error) => {
                let mut row = rollback_row(item, None);
                let conflict = matches!(&undo, Err(PublishError::Conflict(_)));
                let error = match undo {
                    Ok(()) => error,
                    Err(undo_error) => format!("{error}; {}", undo_error.into_message()),
                };
                row["error"] = serde_json::json!(error);
                if conflict {
                    row["conflict"] = serde_json::json!(true);
                }
                report.failed.push(row);
                continue;
            }
        };
        match undo {
            Ok(()) if observed == item.before_digest => {
                report.restored.push(rollback_row(item, observed));
            }
            Ok(()) => {
                let mut row = rollback_row(item, observed);
                row["error"] =
                    serde_json::json!("the file did not come back to its pre-merge digest");
                report.failed.push(row);
            }
            Err(error) => {
                let conflict = matches!(error, PublishError::Conflict(_));
                let mut row = rollback_row(item, observed);
                if conflict {
                    row["conflict"] = serde_json::json!(true);
                }
                row["error"] = serde_json::json!(error.into_message());
                report.failed.push(row);
            }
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

/// Why a conditional merge publish refused or failed before the file could be replaced.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum PublishError {
    /// A concurrent third-party version (create, change, deletion or holder) won; nothing was
    /// overwritten and the newer state was preserved.
    Conflict(String),
    /// An I/O failure that is not a detectable concurrent change.
    Io(String),
    /// The new bytes were published, but the previous version's unique backup could not be
    /// removed. The target holds the new bytes and the backup is kept as a recovery clue.
    Cleanup(String),
}

impl PublishError {
    pub(super) fn into_message(self) -> String {
        match self {
            PublishError::Conflict(message)
            | PublishError::Io(message)
            | PublishError::Cleanup(message) => message,
        }
    }
}

fn publish_seam(stage: &str, destination: &Path) -> String {
    format!(
        "tasks.merge.publish.{stage}.{}",
        pet_kernel::paths::display_path(destination)
    )
}

fn path_lock_key(path: &Path) -> String {
    let display = pet_kernel::paths::display_path(path);
    if cfg!(windows) {
        display.to_lowercase()
    } else {
        display
    }
}

/// Registry of live per-path publish locks. Entries are weak references: a path with no
/// publisher holding its lock is dropped on the next lookup, so the registry stays bounded by
/// the currently live publishes instead of growing with every path ever merged.
static PATH_LOCKS: OnceLock<Mutex<BTreeMap<String, Weak<Mutex<()>>>>> = OnceLock::new();

/// One in-process lock per destination path. The Windows handle constraint below also excludes
/// other processes; this lock keeps two merge publishes inside this process from interleaving
/// their verification and replace steps. Lookup and insertion happen under the registry lock, so
/// two threads asking for the same path while a holder is alive always receive the same mutex.
fn path_lock_for(path: &Path) -> Arc<Mutex<()>> {
    let registry = PATH_LOCKS.get_or_init(|| Mutex::new(BTreeMap::new()));
    let key = path_lock_key(path);
    let mut map = registry.lock().unwrap_or_else(|poison| poison.into_inner());
    map.retain(|_, weak| weak.strong_count() > 0);
    if let Some(existing) = map.get(&key).and_then(Weak::upgrade) {
        return existing;
    }
    let lock = Arc::new(Mutex::new(()));
    map.insert(key, Arc::downgrade(&lock));
    lock
}

struct StagedBytes {
    path: PathBuf,
}

impl StagedBytes {
    fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for StagedBytes {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

fn stage_bytes(destination: &Path, bytes: &[u8]) -> Result<StagedBytes, PublishError> {
    use std::io::Write;
    let parent = destination.parent().ok_or_else(|| {
        PublishError::Io(format!(
            "{}: merge target has no parent",
            destination.display()
        ))
    })?;
    std::fs::create_dir_all(parent).map_err(|error| {
        PublishError::Io(format!(
            "{}: merge parent directory failed: {error}",
            destination.display()
        ))
    })?;
    // One shared unique-name helper with `pet_tools::write_atomically`: concurrent writers
    // in this process stage in distinct files, so an ordinary write cannot truncate a merge's
    // staged bytes (or vice versa) even while the merge is paused at its failsafe seam.
    let temp = pet_tools::unique_staging_path(destination);
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)
        .map_err(|error| {
            PublishError::Io(format!(
                "{}: merge staging file failed: {error}",
                destination.display()
            ))
        })?;
    let staged = (|| -> std::io::Result<()> {
        let half = bytes.len() / 2;
        file.write_all(&bytes[..half])?;
        pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_TEMP_PREFIXED);
        file.write_all(&bytes[half..])?;
        file.sync_all()
    })();
    if let Err(error) = staged {
        drop(file);
        let _ = std::fs::remove_file(&temp);
        return Err(PublishError::Io(format!(
            "{}: merge staging write failed: {error}",
            destination.display()
        )));
    }
    Ok(StagedBytes { path: temp })
}

#[cfg(windows)]
fn is_sharing_violation(error: &std::io::Error) -> bool {
    matches!(error.raw_os_error(), Some(32) | Some(33))
}

fn conditional_create(
    destination: &Path,
    staged: &StagedBytes,
    relative: &str,
) -> Result<(), PublishError> {
    match std::fs::symlink_metadata(destination) {
        Ok(_) => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target appeared before publish; the existing version was preserved"
            )));
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target unreadable before publish: {error}"
            )));
        }
    }
    match std::fs::hard_link(staged.path(), destination) {
        Ok(()) => {
            let _ = std::fs::remove_file(staged.path());
            Ok(())
        }
        Err(error) => {
            let exists = std::fs::symlink_metadata(destination).is_ok();
            if exists || error.kind() == std::io::ErrorKind::AlreadyExists {
                Err(PublishError::Conflict(format!(
                    "{relative}: target appeared before publish; the existing version was preserved"
                )))
            } else {
                Err(PublishError::Io(format!(
                    "{relative}: conditional create failed: {error}"
                )))
            }
        }
    }
}

fn conditional_delete_absent(destination: &Path, relative: &str) -> Result<(), PublishError> {
    match std::fs::symlink_metadata(destination) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Ok(_) => Err(PublishError::Conflict(format!(
            "{relative}: target appeared before delete; the existing version was preserved"
        ))),
        Err(error) => Err(PublishError::Io(format!(
            "{relative}: target unreadable before delete: {error}"
        ))),
    }
}

#[cfg(windows)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct WindowsFileIdentity {
    volume_serial: u32,
    file_index_high: u32,
    file_index_low: u32,
}

#[cfg(windows)]
#[repr(C)]
struct WindowsFileTime {
    low: u32,
    high: u32,
}

#[cfg(windows)]
#[repr(C)]
struct ByHandleFileInformation {
    file_attributes: u32,
    creation_time: WindowsFileTime,
    last_access_time: WindowsFileTime,
    last_write_time: WindowsFileTime,
    volume_serial_number: u32,
    file_size_high: u32,
    file_size_low: u32,
    number_of_links: u32,
    file_index_high: u32,
    file_index_low: u32,
}

#[cfg(windows)]
#[repr(C)]
struct FileRenameInfoHeader {
    flags: u32,
    root_directory: *mut std::ffi::c_void,
    file_name_length: u32,
}

#[cfg(windows)]
#[repr(C)]
struct FileDispositionInfo {
    delete_file: i32,
}

#[cfg(windows)]
#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetFileInformationByHandle(
        file: *mut std::ffi::c_void,
        information: *mut ByHandleFileInformation,
    ) -> i32;
    fn SetFileInformationByHandle(
        handle: *mut std::ffi::c_void,
        class: i32,
        data: *const std::ffi::c_void,
        size: u32,
    ) -> i32;
}

#[cfg(windows)]
fn windows_file_identity(file: &std::fs::File) -> std::io::Result<WindowsFileIdentity> {
    use std::os::windows::io::AsRawHandle;
    let mut info = ByHandleFileInformation {
        file_attributes: 0,
        creation_time: WindowsFileTime { low: 0, high: 0 },
        last_access_time: WindowsFileTime { low: 0, high: 0 },
        last_write_time: WindowsFileTime { low: 0, high: 0 },
        volume_serial_number: 0,
        file_size_high: 0,
        file_size_low: 0,
        number_of_links: 0,
        file_index_high: 0,
        file_index_low: 0,
    };
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(WindowsFileIdentity {
        volume_serial: info.volume_serial_number,
        file_index_high: info.file_index_high,
        file_index_low: info.file_index_low,
    })
}

/// Renames the file referenced by `file` (not whichever file currently sits at a path) to
/// `destination`, optionally replacing an existing destination.
#[cfg(windows)]
fn windows_rename_handle(
    file: &std::fs::File,
    destination: &Path,
    replace: bool,
) -> std::io::Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use std::os::windows::io::AsRawHandle;
    let name: Vec<u16> = destination.as_os_str().encode_wide().collect();
    let name_offset =
        std::mem::offset_of!(FileRenameInfoHeader, file_name_length) + std::mem::size_of::<u32>();
    let mut buffer = vec![0u8; name_offset + (name.len() + 1) * 2];
    unsafe {
        let header = buffer.as_mut_ptr() as *mut FileRenameInfoHeader;
        (*header).flags = if replace { 1 } else { 0 };
        (*header).root_directory = std::ptr::null_mut();
        (*header).file_name_length = (name.len() * 2) as u32;
        std::ptr::copy_nonoverlapping(
            name.as_ptr() as *const u8,
            buffer.as_mut_ptr().add(name_offset),
            name.len() * 2,
        );
    }
    let ok = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            3,
            buffer.as_ptr() as *const std::ffi::c_void,
            buffer.len() as u32,
        )
    };
    if ok == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(windows)]
fn windows_mark_handle_delete(file: &std::fs::File) -> std::io::Result<()> {
    use std::os::windows::io::AsRawHandle;
    let info = FileDispositionInfo { delete_file: 1 };
    let ok = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            4,
            &info as *const _ as *const std::ffi::c_void,
            std::mem::size_of::<FileDispositionInfo>() as u32,
        )
    };
    if ok == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

/// Decides the outcome of the Windows backup cleanup after the new bytes were linked in.
///
/// Success is proven only by the backup no longer being there after the fallback removal attempt.
/// A failed mark-delete or removal with the backup still present returns [`PublishError::Cleanup`]
/// naming the kept path, instead of silently swallowing the error and forgetting the recovery clue.
fn finish_windows_backup_cleanup(
    relative: &str,
    backup: &Path,
    marked: std::io::Result<()>,
    backup_present: impl Fn() -> bool,
    remove_backup: impl FnOnce() -> std::io::Result<()>,
) -> Result<(), PublishError> {
    let mark_error = marked.err();
    let mut remove_error = None;
    if backup_present() {
        if let Err(error) = remove_backup() {
            if backup_present() {
                remove_error = Some(error);
            }
        }
    }
    if !backup_present() {
        return Ok(());
    }
    let error = remove_error
        .or(mark_error)
        .map(|error| error.to_string())
        .unwrap_or_else(|| "the previous-version backup is still present".to_string());
    Err(PublishError::Cleanup(format!(
        "{relative}: the new bytes were published, but the previous version could not be removed from {}: {error}",
        pet_kernel::paths::display_path(backup)
    )))
}

#[cfg(windows)]
fn verify_windows_path_identity(
    destination: &Path,
    held_identity: WindowsFileIdentity,
    relative: &str,
) -> Result<(), PublishError> {
    let path_file = match std::fs::File::open(destination) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target was deleted during publish; the deletion was preserved"
            )));
        }
        Err(error) if is_sharing_violation(&error) => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target is held by another writer; the newer version was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target path unreadable during publish: {error}"
            )));
        }
    };
    let path_identity = windows_file_identity(&path_file).map_err(|error| {
        PublishError::Io(format!("{relative}: target path identity failed: {error}"))
    })?;
    if path_identity != held_identity {
        return Err(PublishError::Conflict(format!(
            "{relative}: target path was replaced during publish; the newer version was preserved"
        )));
    }
    Ok(())
}

#[cfg(windows)]
fn conditional_replace(
    destination: &Path,
    expected: &str,
    staged: &StagedBytes,
    relative: &str,
) -> Result<(), PublishError> {
    use std::io::Read;
    use std::os::windows::fs::OpenOptionsExt;
    // FILE_SHARE_READ | FILE_SHARE_DELETE: denies external write opens (including handles that
    // already exist with write access), while allowing readers and a deleter/renamer. The
    // handle itself is what we move, so a later path swap cannot redirect the operation.
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(true);
    options.share_mode(0x0000_0005).access_mode(0xC001_0000);
    let mut file = match options.open(destination) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target disappeared before publish; the deletion was preserved"
            )));
        }
        Err(error) if is_sharing_violation(&error) => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target is held by another writer; the newer version was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target open failed: {error}"
            )));
        }
    };
    let mut current = Vec::new();
    file.read_to_end(&mut current)
        .map_err(|error| PublishError::Io(format!("{relative}: target unreadable: {error}")))?;
    if pet_kernel::canonical::sha256_digest(&current) != expected {
        return Err(PublishError::Conflict(format!(
            "{relative}: parent changed at commit; the newer version was preserved"
        )));
    }
    let held_identity = windows_file_identity(&file).map_err(|error| {
        PublishError::Io(format!("{relative}: target identity failed: {error}"))
    })?;
    pet_kernel::failpoint::hit(&publish_seam("after_preimage_check", destination));
    verify_windows_path_identity(destination, held_identity, relative)?;
    pet_kernel::failpoint::hit(&publish_seam(
        "after_identity_check_before_publish",
        destination,
    ));
    // Move the verified file A by handle to a unique backup name. This operates on A even if
    // a third party moved A away and put B at the destination path after the identity check.
    let backup = pet_tools::unique_sibling_path(destination, "merge-old");
    if let Err(error) = windows_rename_handle(&file, &backup, false) {
        let destination_exists = std::fs::symlink_metadata(destination).is_ok();
        if destination_exists {
            return Err(PublishError::Conflict(format!(
                "{relative}: target path changed while moving the verified file aside: {error}"
            )));
        }
        return Err(PublishError::Io(format!(
            "{relative}: moving the verified file aside failed: {error}"
        )));
    }
    // The crash window: `destination` is missing and the verified previous version lives at the
    // unique merge-old backup. Recovery (startup or the next merge) uses that exact name.
    pet_kernel::failpoint::hit(&publish_seam("after_rename_before_link", destination));
    // Publish new bytes with a no-overwrite hard link. If a third party B created the path
    // while A was being moved, this fails and B stays untouched.
    match std::fs::hard_link(staged.path(), destination) {
        Ok(()) => {
            pet_kernel::failpoint::hit(&publish_seam("after_link_before_cleanup", destination));
            let marked = windows_mark_handle_delete(&file);
            drop(file);
            finish_windows_backup_cleanup(
                relative,
                &backup,
                marked,
                || std::fs::symlink_metadata(&backup).is_ok(),
                || std::fs::remove_file(&backup),
            )
        }
        Err(link_error) => {
            let occupied = std::fs::symlink_metadata(destination).is_ok();
            if !occupied {
                // Restore A only onto an empty destination, never over B.
                match windows_rename_handle(&file, destination, false) {
                    Ok(()) => {
                        drop(file);
                        return Err(PublishError::Io(format!(
                            "{relative}: publish link failed: {link_error}"
                        )));
                    }
                    Err(restore_error) => {
                        let appeared = std::fs::symlink_metadata(destination).is_ok();
                        drop(file);
                        if appeared {
                            return Err(PublishError::Conflict(format!(
                                "{relative}: target appeared while publishing; the newer version was preserved (previous version kept at {})",
                                pet_kernel::paths::display_path(&backup)
                            )));
                        }
                        return Err(PublishError::Io(format!(
                            "{relative}: publish link failed ({link_error}) and the previous version could not be restored ({restore_error}); it remains at {}",
                            pet_kernel::paths::display_path(&backup)
                        )));
                    }
                }
            }
            drop(file);
            Err(PublishError::Conflict(format!(
                "{relative}: target was created or replaced during publish; the newer version was preserved (previous version kept at {})",
                pet_kernel::paths::display_path(&backup)
            )))
        }
    }
}

#[cfg(not(windows))]
fn conditional_replace(
    destination: &Path,
    expected: &str,
    staged: &StagedBytes,
    relative: &str,
) -> Result<(), PublishError> {
    use std::io::Read;
    use std::os::unix::fs::MetadataExt;
    // POSIX has no mandatory per-file handle sharing. Open the target, verify identity+digest,
    // pass the seam, then re-open and verify the same identity+digest again before the rename;
    // the remaining check-to-rename window is best-effort on this platform.
    let mut held = match std::fs::File::open(destination) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target disappeared before publish; the deletion was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target open failed: {error}"
            )));
        }
    };
    let held_meta = held.metadata().map_err(|error| {
        PublishError::Io(format!("{relative}: target metadata failed: {error}"))
    })?;
    let mut current = Vec::new();
    held.read_to_end(&mut current)
        .map_err(|error| PublishError::Io(format!("{relative}: target unreadable: {error}")))?;
    if pet_kernel::canonical::sha256_digest(&current) != expected {
        return Err(PublishError::Conflict(format!(
            "{relative}: parent changed at commit; the newer version was preserved"
        )));
    }
    pet_kernel::failpoint::hit(&publish_seam("after_preimage_check", destination));
    let mut path_file = match std::fs::File::open(destination) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target was deleted during publish; the deletion was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target path unreadable during publish: {error}"
            )));
        }
    };
    let path_meta = path_file.metadata().map_err(|error| {
        PublishError::Io(format!("{relative}: target path metadata failed: {error}"))
    })?;
    if (path_meta.dev(), path_meta.ino()) != (held_meta.dev(), held_meta.ino()) {
        return Err(PublishError::Conflict(format!(
            "{relative}: target path was replaced during publish; the newer version was preserved"
        )));
    }
    let mut path_current = Vec::new();
    path_file.read_to_end(&mut path_current).map_err(|error| {
        PublishError::Io(format!("{relative}: target path unreadable: {error}"))
    })?;
    if pet_kernel::canonical::sha256_digest(&path_current) != expected {
        return Err(PublishError::Conflict(format!(
            "{relative}: target changed during publish; the newer version was preserved"
        )));
    }
    match std::fs::rename(staged.path(), destination) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Err(PublishError::Conflict(
            format!("{relative}: target disappeared during publish; the deletion was preserved"),
        )),
        Err(error) => Err(PublishError::Io(format!(
            "{relative}: publish rename failed: {error}"
        ))),
    }
}

#[cfg(windows)]
fn conditional_delete(
    destination: &Path,
    expected: &str,
    relative: &str,
) -> Result<(), PublishError> {
    use std::io::Read;
    use std::os::windows::fs::OpenOptionsExt;
    // share_mode(0) + read/write/delete access: no other process can read, write, rename or
    // delete while the expected digest is verified and the delete is marked pending.
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(true);
    options.share_mode(0).access_mode(0xC001_0000);
    let mut file = match options.open(destination) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target disappeared before delete; the deletion was preserved"
            )));
        }
        Err(error) if is_sharing_violation(&error) => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target is held by another writer; the newer version was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target open failed: {error}"
            )));
        }
    };
    let mut current = Vec::new();
    file.read_to_end(&mut current)
        .map_err(|error| PublishError::Io(format!("{relative}: target unreadable: {error}")))?;
    if pet_kernel::canonical::sha256_digest(&current) != expected {
        return Err(PublishError::Conflict(format!(
            "{relative}: parent changed at commit; the newer version was preserved"
        )));
    }
    pet_kernel::failpoint::hit(&publish_seam("after_preimage_check", destination));
    windows_mark_handle_delete(&file).map_err(|error| {
        PublishError::Io(format!("{relative}: conditional delete failed: {error}"))
    })?;
    drop(file);
    Ok(())
}

#[cfg(not(windows))]
fn conditional_delete(
    destination: &Path,
    expected: &str,
    relative: &str,
) -> Result<(), PublishError> {
    use std::os::unix::fs::MetadataExt;
    // POSIX has no mandatory handle sharing: verify identity+digest after the seam and just
    // before the unlink; the check-to-unlink window remains best-effort.
    let held_meta = match std::fs::metadata(destination) {
        Ok(meta) => meta,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target disappeared before delete; the deletion was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target unreadable: {error}"
            )));
        }
    };
    pet_kernel::failpoint::hit(&publish_seam("after_preimage_check", destination));
    let path_meta = match std::fs::metadata(destination) {
        Ok(meta) => meta,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(PublishError::Conflict(format!(
                "{relative}: target disappeared during delete; the deletion was preserved"
            )));
        }
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target path metadata failed: {error}"
            )));
        }
    };
    if (path_meta.dev(), path_meta.ino()) != (held_meta.dev(), held_meta.ino()) {
        return Err(PublishError::Conflict(format!(
            "{relative}: target path was replaced during delete; the newer version was preserved"
        )));
    }
    let current = match std::fs::read(destination) {
        Ok(bytes) => Some(pet_kernel::canonical::sha256_digest(&bytes)),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => {
            return Err(PublishError::Io(format!(
                "{relative}: target unreadable: {error}"
            )));
        }
    };
    if current.as_deref() != Some(expected) {
        return Err(PublishError::Conflict(format!(
            "{relative}: parent changed at commit; the newer version was preserved"
        )));
    }
    match std::fs::remove_file(destination) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Err(PublishError::Conflict(
            format!("{relative}: target disappeared during delete; the deletion was preserved"),
        )),
        Err(error) => Err(PublishError::Io(format!(
            "{relative}: conditional delete failed: {error}"
        ))),
    }
}

/// Runs the conditional replace/delete/create at one destination. `recheck` re-resolves the
/// path from `(root, relative)` after the before-publish seam (merge publishes); rollback passes
/// `None` and uses the exact destination it recorded.
fn conditional_publish_at(
    destination: &Path,
    relative: &str,
    expected_before: Option<&str>,
    bytes: Option<&[u8]>,
    recheck: Option<(&Path, &str)>,
) -> Result<(), PublishError> {
    // Hold the per-path lock from staging through the conditional replace: two in-process
    // publishes of the same path cannot share a staging file or interleave check and publish.
    let lock = path_lock_for(destination);
    let _guard = lock.lock().unwrap_or_else(|poison| poison.into_inner());
    let staged = match bytes {
        Some(content) => Some(stage_bytes(destination, content)?),
        None => None,
    };
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    pet_kernel::failpoint::hit(&publish_seam("before_publish", destination));
    let resolved;
    let destination = if let Some((root, rel)) = recheck {
        // Re-resolve after the seam: a parent component may have become a link/reparse point.
        resolved = merge_path(root, rel).map_err(PublishError::Io)?;
        &resolved
    } else {
        destination
    };
    match (expected_before, bytes, staged.as_ref()) {
        (Some(expected), Some(_), Some(staged)) => {
            conditional_replace(destination, expected, staged, relative)?;
            pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_AFTER_PUBLISH);
            Ok(())
        }
        (None, Some(_), Some(staged)) => {
            conditional_create(destination, staged, relative)?;
            pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_AFTER_PUBLISH);
            Ok(())
        }
        (Some(expected), None, None) => {
            conditional_delete(destination, expected, relative)?;
            pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_AFTER_PUBLISH);
            Ok(())
        }
        (None, None, None) => conditional_delete_absent(destination, relative),
        _ => unreachable!("staged bytes match the write/delete shape"),
    }
}

/// Publishes one merge change conditionally: the target must still hold the frozen pre-image
/// after the existing before-publish seam, and the check is combined with a per-path lock plus
/// (on Windows) a target-handle sharing constraint and identity check held through the replace.
pub(super) fn publish_merge_change(
    root: &Path,
    relative: &str,
    expected_before: Option<&str>,
    bytes: Option<&[u8]>,
) -> Result<(), PublishError> {
    let destination = merge_path(root, relative).map_err(PublishError::Io)?;
    conditional_publish_at(
        &destination,
        relative,
        expected_before,
        bytes,
        Some((root, relative)),
    )
}

/// Parses the exact sibling name [`pet_tools::unique_sibling_path`] gives a merge backup:
/// `.{target}.{pid}-{sequence}.merge-old`. Anything else is an ordinary user file.
fn parse_merge_backup_name(name: &str) -> Option<(String, u32, u64)> {
    let rest = name.strip_prefix('.')?;
    let rest = rest.strip_suffix(".merge-old")?;
    let (target, pid_sequence) = rest.rsplit_once('.')?;
    if target.is_empty() {
        return None;
    }
    let (pid, sequence) = pid_sequence.split_once('-')?;
    if pid.is_empty()
        || sequence.is_empty()
        || !pid.bytes().all(|byte| byte.is_ascii_digit())
        || !sequence.bytes().all(|byte| byte.is_ascii_digit())
    {
        return None;
    }
    Some((
        target.to_string(),
        pid.parse().ok()?,
        sequence.parse().ok()?,
    ))
}

fn is_merge_staging_name(name: &str, target_name: &str) -> bool {
    let Some(rest) = name.strip_prefix('.') else {
        return false;
    };
    let Some(rest) = rest.strip_prefix(target_name) else {
        return false;
    };
    let Some(rest) = rest.strip_prefix('.') else {
        return false;
    };
    let Some((pid_sequence, pid)) = rest.rsplit_once(".tmp-") else {
        return false;
    };
    if pid.is_empty() || !pid.bytes().all(|byte| byte.is_ascii_digit()) {
        return false;
    }
    let Some((first, second)) = pid_sequence.split_once('-') else {
        return false;
    };
    !first.is_empty()
        && !second.is_empty()
        && first.bytes().all(|byte| byte.is_ascii_digit())
        && second.bytes().all(|byte| byte.is_ascii_digit())
}

fn merge_backup_candidates(directory: &Path, target_name: &str) -> Result<Vec<PathBuf>, String> {
    let entries = match std::fs::read_dir(directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => {
            return Err(format!(
                "merge backup directory {} is unreadable: {error}",
                pet_kernel::paths::display_path(directory)
            ))
        }
    };
    let mut backups = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        if parse_merge_backup_name(name).is_none_or(|(target, _, _)| target != target_name) {
            continue;
        }
        let path = entry.path();
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.is_file() || meta.file_type().is_symlink() {
            continue;
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                continue;
            }
        }
        backups.push(path);
    }
    backups.sort();
    Ok(backups)
}

fn same_file_identity(left: &Path, right: &Path) -> Result<bool, String> {
    #[cfg(windows)]
    {
        let left_file = std::fs::File::open(left).map_err(|error| {
            format!(
                "merge backup file {} could not be opened: {error}",
                pet_kernel::paths::display_path(left)
            )
        })?;
        let right_file = std::fs::File::open(right).map_err(|error| {
            format!(
                "merge target {} could not be opened: {error}",
                pet_kernel::paths::display_path(right)
            )
        })?;
        let left_identity = windows_file_identity(&left_file).map_err(|error| {
            format!(
                "merge backup identity {} failed: {error}",
                pet_kernel::paths::display_path(left)
            )
        })?;
        let right_identity = windows_file_identity(&right_file).map_err(|error| {
            format!(
                "merge target identity {} failed: {error}",
                pet_kernel::paths::display_path(right)
            )
        })?;
        Ok(left_identity == right_identity)
    }
    #[cfg(not(windows))]
    {
        use std::os::unix::fs::MetadataExt;
        let left_meta = std::fs::metadata(left).map_err(|error| {
            format!(
                "merge backup metadata {} failed: {error}",
                pet_kernel::paths::display_path(left)
            )
        })?;
        let right_meta = std::fs::metadata(right).map_err(|error| {
            format!(
                "merge target metadata {} failed: {error}",
                pet_kernel::paths::display_path(right)
            )
        })?;
        Ok((left_meta.dev(), left_meta.ino()) == (right_meta.dev(), right_meta.ino()))
    }
}

fn same_bytes(left: &Path, right: &Path) -> Result<bool, String> {
    let left_bytes = std::fs::read(left).map_err(|error| {
        format!(
            "merge backup {} could not be read: {error}",
            pet_kernel::paths::display_path(left)
        )
    })?;
    let right_bytes = std::fs::read(right).map_err(|error| {
        format!(
            "merge target {} could not be read: {error}",
            pet_kernel::paths::display_path(right)
        )
    })?;
    Ok(left_bytes == right_bytes)
}

fn matching_merge_staging_links(destination: &Path) -> Vec<PathBuf> {
    let Some(parent) = destination.parent() else {
        return Vec::new();
    };
    let Some(target_name) = destination.file_name().and_then(|name| name.to_str()) else {
        return Vec::new();
    };
    let Ok(entries) = std::fs::read_dir(parent) else {
        return Vec::new();
    };
    let mut links = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        if !is_merge_staging_name(name, target_name) {
            continue;
        }
        let path = entry.path();
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.is_file() || meta.file_type().is_symlink() {
            continue;
        }
        if same_file_identity(destination, &path).unwrap_or(false) {
            links.push(path);
        }
    }
    links
}

fn recover_one_merge_backup(destination: &Path, backup: &Path) -> Result<String, String> {
    let backup_display = pet_kernel::paths::display_path(backup);
    let target_display = pet_kernel::paths::display_path(destination);
    let target_exists = match std::fs::symlink_metadata(destination) {
        Ok(meta) => Some(meta),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => {
            return Err(format!(
                "merge backup {backup_display}: target {target_display} is unreadable: {error}"
            ))
        }
    };
    let Some(target_meta) = target_exists else {
        return match std::fs::hard_link(backup, destination) {
            Ok(()) => {
                if let Err(error) = std::fs::remove_file(backup) {
                    if std::fs::symlink_metadata(backup).is_ok() {
                        return Err(format!(
                            "merge backup {backup_display} restored {target_display}, but the backup itself could not be removed: {error}"
                        ));
                    }
                }
                Ok(format!("restored {target_display} from {backup_display}"))
            }
            Err(error) => {
                if std::fs::symlink_metadata(destination).is_ok() {
                    Err(format!(
                        "merge backup {backup_display} preserved because target {target_display} appeared; the existing target was not overwritten"
                    ))
                } else {
                    Err(format!(
                        "merge backup {backup_display} could not restore missing target {target_display}: {error}"
                    ))
                }
            }
        };
    };
    if !target_meta.is_file() || target_meta.file_type().is_symlink() {
        return Err(format!(
            "merge backup {backup_display} preserved beside existing non-file target {target_display}"
        ));
    }
    if same_file_identity(destination, backup)? || same_bytes(destination, backup)? {
        if let Err(error) = std::fs::remove_file(backup) {
            if std::fs::symlink_metadata(backup).is_ok() {
                return Err(format!(
                    "merge backup {backup_display} is redundant with {target_display}, but could not be removed: {error}"
                ));
            }
        }
        return Ok(format!(
            "removed redundant merge backup {backup_display} beside {target_display}"
        ));
    }
    let staging_links = matching_merge_staging_links(destination);
    if !staging_links.is_empty() {
        for link in &staging_links {
            if let Err(error) = std::fs::remove_file(link) {
                if std::fs::symlink_metadata(link).is_ok() {
                    return Err(format!(
                        "merge backup {backup_display}: could not remove completed staging link {}: {error}",
                        pet_kernel::paths::display_path(link)
                    ));
                }
            }
        }
        if let Err(error) = std::fs::remove_file(backup) {
            if std::fs::symlink_metadata(backup).is_ok() {
                return Err(format!(
                    "merge backup {backup_display} was published to {target_display}, but the backup could not be removed: {error}"
                ));
            }
        }
        return Ok(format!(
            "completed the published merge at {target_display} from {backup_display}"
        ));
    }
    Err(format!(
        "merge backup {backup_display} remains beside existing target {target_display}; the target was preserved and not overwritten"
    ))
}

/// Recovers the unique merge backup for one destination, if one exists.
pub(super) fn recover_merge_backups_for(destination: &Path) -> Result<Vec<String>, String> {
    let Some(parent) = destination.parent() else {
        return Ok(Vec::new());
    };
    let directory = if parent.as_os_str().is_empty() {
        Path::new(".")
    } else {
        parent
    };
    let Some(target_name) = destination.file_name().and_then(|name| name.to_str()) else {
        return Ok(Vec::new());
    };
    let backups = merge_backup_candidates(directory, target_name)?;
    if backups.is_empty() {
        return Ok(Vec::new());
    }
    if backups.len() > 1 {
        let names: Vec<String> = backups
            .iter()
            .map(|path| pet_kernel::paths::display_path(path))
            .collect();
        return Err(format!(
            "ambiguous merge backups for {}: {}; refusing to guess",
            pet_kernel::paths::display_path(destination),
            names.join(", ")
        ));
    }
    Ok(vec![recover_one_merge_backup(destination, &backups[0])?])
}

fn collect_merge_backups(
    directory: &Path,
    found: &mut BTreeMap<PathBuf, Vec<PathBuf>>,
    depth: usize,
) -> Result<(), String> {
    if depth > 24 {
        return Ok(());
    }
    let entries = match std::fs::read_dir(directory) {
        Ok(entries) => entries,
        // A directory this process cannot list cannot contain a backup it can safely act on;
        // keep going with the rest of the tree rather than blocking startup on an unrelated
        // permission problem.
        Err(_) => return Ok(()),
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                continue;
            }
        }
        if meta.is_dir() {
            collect_merge_backups(&path, found, depth + 1)?;
            continue;
        }
        if !meta.is_file() {
            continue;
        }
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        let Some((target_name, _, _)) = parse_merge_backup_name(name) else {
            continue;
        };
        let parent = path.parent().unwrap_or(directory);
        found
            .entry(parent.join(target_name))
            .or_default()
            .push(path);
    }
    Ok(())
}

/// Startup recovery: finds every unique merge-old backup under `root` and restores or completes
/// it to a definite state. Ambiguous backups are left untouched and named in the error; ordinary
/// files never match the generated name and are never removed.
pub(super) fn recover_merge_backups_in(root: &Path) -> Result<Vec<String>, String> {
    if !root.is_dir() {
        return Ok(Vec::new());
    }
    let mut found = BTreeMap::<PathBuf, Vec<PathBuf>>::new();
    collect_merge_backups(root, &mut found, 0)?;
    let mut actions = Vec::new();
    for (target, mut backups) in found {
        backups.sort();
        if backups.len() > 1 {
            let names: Vec<String> = backups
                .iter()
                .map(|path| pet_kernel::paths::display_path(path))
                .collect();
            return Err(format!(
                "ambiguous merge backups for {}: {}; refusing to guess",
                pet_kernel::paths::display_path(&target),
                names.join(", ")
            ));
        }
        actions.push(recover_one_merge_backup(&target, &backups[0])?);
    }
    Ok(actions)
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
/// question is the child's own: "is the parent still what this child started from (or already
/// holding this change's target bytes), and is every result still unclaimed?" A parent that moved
/// to anything else is not a merge error to swallow; it is work the model has to look at again.
pub(super) fn recheck_rebuilt(plan: &FrozenMerge) -> Result<(), String> {
    for input in &plan.inputs {
        for change in &input.changed_paths {
            let current = plan.before.get(&change.path).cloned().flatten();
            if current != change.before_sha && current != change.after_sha {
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
    allow_unset_digest: bool,
) -> Result<(), String> {
    let digest_omitted = allow_unset_digest && digest.is_empty();
    if !rebuilt {
        if digest_omitted {
            if plan.owner.profile_id != identity.profile_id
                || plan.owner.session_id != identity.session_id
                || plan.owner.branch_id != identity.branch_id
                || plan.owner.turn_id != identity.turn_id
            {
                return Err("frozen merge digest or parent identity mismatch".into());
            }
            return Ok(());
        }
        return check_merge_owner(plan, identity, digest);
    }
    if plan.owner.profile_id != identity.profile_id
        || plan.owner.session_id != identity.session_id
        || plan.owner.branch_id != identity.branch_id
        || plan.owner.turn_id != identity.turn_id
    {
        return Err("this merge belongs to another parent turn".into());
    }
    if digest_omitted {
        return Ok(());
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
    fn parent_and_child_deleting_the_same_path_applies_idempotently() {
        let plan = plan_merge(
            &[child(
                "task:a",
                vec![ChangedPath::deleted("gone.txt", "base")],
            )],
            &parent(vec![ChangedPath::deleted("gone.txt", "base")]),
        );
        assert_eq!(plan.result_kind(), ResultKind::Committed);
        assert!(plan.conflicts().is_empty());
        match &plan.outcomes[0] {
            MergeOutcome::Applied {
                path,
                after_sha,
                change,
                sources,
            } => {
                assert_eq!(path, "gone.txt");
                assert_eq!(*after_sha, None);
                assert_eq!(*change, ChangeKind::Deleted);
                assert_eq!(sources, &["task:a".to_string()]);
            }
            other => panic!("expected an idempotent delete outcome, got {other:?}"),
        }
    }

    #[test]
    fn delete_vs_modify_matrix_keeps_both_parent_child_directions() {
        let parent_delete_child_modify = plan_merge(
            &[child(
                "task:a",
                vec![ChangedPath::modified("a.txt", "base", "child")],
            )],
            &parent(vec![ChangedPath::deleted("a.txt", "base")]),
        );
        assert_eq!(
            parent_delete_child_modify.conflicts()[0].kind,
            ConflictKind::DeleteVsModify
        );
        assert!(parent_delete_child_modify.applied().is_empty());

        let parent_modify_child_delete = plan_merge(
            &[child("task:a", vec![ChangedPath::deleted("a.txt", "base")])],
            &parent(vec![ChangedPath::modified("a.txt", "base", "parent")]),
        );
        assert_eq!(
            parent_modify_child_delete.conflicts()[0].kind,
            ConflictKind::DeleteVsModify
        );
        assert!(parent_modify_child_delete.applied().is_empty());

        let both_children_delete = plan_merge(
            &[
                child("task:a", vec![ChangedPath::deleted("a.txt", "base")]),
                child("task:b", vec![ChangedPath::deleted("a.txt", "base")]),
            ],
            &parent(vec![ChangedPath::deleted("a.txt", "base")]),
        );
        assert_eq!(both_children_delete.result_kind(), ResultKind::Committed);
        match &both_children_delete.outcomes[0] {
            MergeOutcome::Applied {
                after_sha,
                change,
                sources,
                ..
            } => {
                assert_eq!(*after_sha, None);
                assert_eq!(*change, ChangeKind::Deleted);
                assert_eq!(sources, &["task:a".to_string(), "task:b".to_string()]);
            }
            other => panic!("expected an idempotent delete outcome, got {other:?}"),
        }
    }

    #[test]
    fn same_content_and_stale_base_semantics_are_preserved() {
        let agreed = plan_merge(
            &[
                child(
                    "task:a",
                    vec![ChangedPath::modified("a.txt", "base", "same")],
                ),
                child(
                    "task:b",
                    vec![ChangedPath::modified("a.txt", "base", "same")],
                ),
            ],
            &parent(vec![]),
        );
        match &agreed.outcomes[0] {
            MergeOutcome::Applied {
                after_sha, sources, ..
            } => {
                assert_eq!(after_sha.as_deref(), Some("same"));
                assert_eq!(sources, &["task:a".to_string(), "task:b".to_string()]);
            }
            other => panic!("expected the agreed content to apply, got {other:?}"),
        }

        let stale = plan_merge(
            &[child(
                "task:a",
                vec![ChangedPath::modified("a.txt", "base", "child")],
            )],
            &parent(vec![ChangedPath::modified(
                "a.txt",
                "base",
                "parent third version",
            )]),
        );
        assert_eq!(stale.conflicts()[0].kind, ConflictKind::StaleBase);
        assert!(stale.applied().is_empty());
    }

    #[test]
    fn a_failed_child_contributes_no_claims() {
        let mut failed = child("task:a", vec![ChangedPath::added("notes.md", "aaa")]);
        failed.kind = ResultKind::Failed;
        let plan = plan_merge(&[failed], &parent(vec![]));
        assert!(plan.outcomes.is_empty());
    }

    #[test]
    fn path_locks_are_weakly_reclaimed_and_contended_lookups_share_one_lock() {
        use std::sync::mpsc;
        let base = std::env::temp_dir().join(format!(
            "pet-merge-path-lock-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let one = base.join("one.txt");
        let two = base.join("two.txt");
        let three = base.join("three.txt");
        let key_one = path_lock_key(&one);
        let key_two = path_lock_key(&two);
        let key_three = path_lock_key(&three);

        let holder = path_lock_for(&one);
        {
            let map = PATH_LOCKS
                .get()
                .expect("registry initialized")
                .lock()
                .unwrap_or_else(|poison| poison.into_inner());
            assert!(map.contains_key(&key_one), "live lock is registered");
        }
        let mut joins = Vec::new();
        for _ in 0..8 {
            let path = one.clone();
            let (tx, rx) = mpsc::channel();
            let join = std::thread::spawn(move || {
                let lock = path_lock_for(&path);
                tx.send(lock).expect("send lock");
            });
            joins.push((join, rx));
        }
        let mut locks = Vec::new();
        for (join, rx) in joins {
            join.join().expect("lookup thread joins");
            locks.push(rx.recv().expect("lookup lock"));
        }
        for lock in &locks {
            assert!(
                Arc::ptr_eq(&holder, lock),
                "concurrent lookups for a live path must share the exact lock"
            );
        }
        drop(locks);
        drop(holder);

        let second = path_lock_for(&two);
        {
            let map = PATH_LOCKS
                .get()
                .expect("registry initialized")
                .lock()
                .unwrap_or_else(|poison| poison.into_inner());
            assert!(
                !map.contains_key(&key_one),
                "a path nobody holds is reclaimed instead of growing the registry"
            );
            assert!(map.contains_key(&key_two));
        }
        drop(second);
        let third = path_lock_for(&three);
        {
            let map = PATH_LOCKS
                .get()
                .expect("registry initialized")
                .lock()
                .unwrap_or_else(|poison| poison.into_inner());
            assert!(!map.contains_key(&key_two));
            assert!(map.contains_key(&key_three));
        }
        drop(third);
    }

    fn recovery_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-merge-recovery-{tag}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("recovery dir");
        dir
    }

    #[test]
    fn merge_backup_names_accept_only_the_generated_strict_shape() {
        assert_eq!(
            parse_merge_backup_name(".a.txt.123-4.merge-old"),
            Some(("a.txt".to_string(), 123, 4))
        );
        assert_eq!(
            parse_merge_backup_name(".hidden.name.1-0.merge-old"),
            Some(("hidden.name".to_string(), 1, 0))
        );
        for ordinary in [
            "a.txt.123-4.merge-old",
            ".a.txt.merge-old",
            ".a.txt.123-x.merge-old",
            ".a.txt.123.merge-old",
            ".a.txt.-4.merge-old",
            ".a.txt.123-4.merge-old.bak",
            "notes.merge-old",
        ] {
            assert_eq!(
                parse_merge_backup_name(ordinary),
                None,
                "not our generated merge backup: {ordinary}"
            );
        }
    }

    #[test]
    fn recovery_restores_unique_backup_and_preserves_ordinary_third_party_and_ambiguous_files() {
        let dir = recovery_dir("unique");
        std::fs::write(dir.join("ordinary.txt"), "keep").unwrap();
        std::fs::write(dir.join("notes.merge-old"), "decoy").unwrap();
        std::fs::write(dir.join(".a.txt.12-0.merge-old"), "base A").unwrap();
        let actions = recover_merge_backups_in(&dir).expect("unique backup recovers");
        assert_eq!(actions.len(), 1, "{actions:?}");
        assert_eq!(
            std::fs::read_to_string(dir.join("a.txt")).unwrap(),
            "base A"
        );
        assert!(!dir.join(".a.txt.12-0.merge-old").exists());
        assert_eq!(
            std::fs::read_to_string(dir.join("ordinary.txt")).unwrap(),
            "keep"
        );
        assert_eq!(
            std::fs::read_to_string(dir.join("notes.merge-old")).unwrap(),
            "decoy"
        );

        std::fs::write(dir.join("b.txt"), "third party B").unwrap();
        let backup_b = dir.join(".b.txt.12-1.merge-old");
        std::fs::write(&backup_b, "base B").unwrap();
        let error = recover_merge_backups_in(&dir).expect_err("B is never overwritten");
        assert!(
            error.contains("merge-old") || error.contains("backup"),
            "{error}"
        );
        assert_eq!(
            std::fs::read_to_string(dir.join("b.txt")).unwrap(),
            "third party B"
        );
        assert_eq!(std::fs::read_to_string(&backup_b).unwrap(), "base B");
        let _ = std::fs::remove_file(dir.join("b.txt"));
        let _ = std::fs::remove_file(&backup_b);

        let first = dir.join(".c.txt.12-2.merge-old");
        let second = dir.join(".c.txt.12-3.merge-old");
        std::fs::write(&first, "base C 1").unwrap();
        std::fs::write(&second, "base C 2").unwrap();
        let error = recover_merge_backups_in(&dir).expect_err("ambiguous backups are not guessed");
        assert!(error.contains("ambiguous"), "{error}");
        assert!(!dir.join("c.txt").exists());
        assert_eq!(std::fs::read_to_string(&first).unwrap(), "base C 1");
        assert_eq!(std::fs::read_to_string(&second).unwrap(), "base C 2");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn recovery_completes_a_published_hard_link_and_cleans_a_redundant_backup() {
        let dir = recovery_dir("complete");
        let target = dir.join("d.txt");
        std::fs::write(&target, "new bytes").unwrap();
        let staged = dir.join(".d.txt.77-0.tmp-77");
        std::fs::hard_link(&target, &staged).unwrap();
        let backup = dir.join(".d.txt.77-1.merge-old");
        std::fs::write(&backup, "old bytes").unwrap();
        let actions = recover_merge_backups_in(&dir).expect("completed publish recovers");
        assert_eq!(actions.len(), 1, "{actions:?}");
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "new bytes");
        assert!(!backup.exists());
        assert!(!staged.exists());

        let redundant = dir.join(".e.txt.88-0.merge-old");
        std::fs::write(dir.join("e.txt"), "same").unwrap();
        std::fs::write(&redundant, "same").unwrap();
        recover_merge_backups_in(&dir).expect("redundant backup is removed");
        assert_eq!(std::fs::read_to_string(dir.join("e.txt")).unwrap(), "same");
        assert!(!redundant.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn backup_cleanup_failures_are_reported_with_the_preserved_recovery_clue() {
        use std::cell::Cell;
        let backup = Path::new("C:/work/.a.txt.12-0.merge-old");
        let denied = || std::io::Error::other("denied");
        let marked = finish_windows_backup_cleanup(
            "a.txt",
            backup,
            Err(denied()),
            || true,
            || {
                Err(std::io::Error::new(
                    std::io::ErrorKind::PermissionDenied,
                    "remove denied",
                ))
            },
        );
        match marked {
            Err(PublishError::Cleanup(message)) => {
                assert!(
                    message.contains("merge-old") && message.contains("remove denied"),
                    "{message}"
                );
            }
            other => panic!("expected a surfaced cleanup failure, got {other:?}"),
        }

        let removed = Cell::new(false);
        let fallback_succeeded = finish_windows_backup_cleanup(
            "a.txt",
            backup,
            Err(denied()),
            || !removed.get(),
            || {
                removed.set(true);
                Ok(())
            },
        );
        assert!(
            fallback_succeeded.is_ok(),
            "a successful fallback removal is a clean finish: {fallback_succeeded:?}"
        );

        let still_there =
            finish_windows_backup_cleanup("a.txt", backup, Err(denied()), || true, || Ok(()));
        match still_there {
            Err(PublishError::Cleanup(message)) => {
                assert!(
                    message.contains("merge-old") && message.contains("denied"),
                    "{message}"
                )
            }
            other => panic!("a backup still present must not be ignored: {other:?}"),
        }

        let called = Cell::new(false);
        let already_gone = finish_windows_backup_cleanup(
            "a.txt",
            backup,
            Ok(()),
            || false,
            || {
                called.set(true);
                Ok(())
            },
        );
        assert!(already_gone.is_ok());
        assert!(!called.get(), "no removal attempt when the backup is gone");
    }
}
