//! §16.3 T2: a finished child's result folded into the parent turn's next request.
//!
//! What travels is a **summary and a reference**, never a child's tool log. The parent has
//! `task.read` for the details; a full log in the parent's prompt would both spend the
//! window on work the parent already delegated and answer a question it did not ask.
//!
//! Acceptance is recorded separately from `consumed_at`, because they are different facts:
//! `consumed_at` says the result was folded into the parent's *delivery* (the workspace
//! merge ran), this one says the parent *model was shown it*. Neither implies the other —
//! a merge can happen while the writing model never saw the summary, and a shown result can
//! fail to merge. Recording acceptance only on an answered request is what keeps one failed
//! request from swallowing a child's work.

use pet_kernel::ports::{ChildAdoption, ChildResultSource, ChildTurnScope};
use pet_store::{Store, TaskResultRow};

/// The heading the parent model reads.
///
/// Fixed text, and it names the block as the assistant's own subtasks: a model that could
/// not recognise the block would either treat it as something the user said or fold it into
/// its own work without attribution.
const CHILD_BLOCK_HEADING: &str = "## Results from the subtasks you spawned in this turn";

/// What the heading is followed by. One sentence, because the alternative — letting the
/// model guess what the block is for — produces both "I did this myself" and "I will now
/// repeat everything the child said".
const CHILD_BLOCK_NOTE: &str = "\
These finished while this turn was still running. Each line is a summary of the child's own \
work; open one with `task.read` to see its details. Report them as your subtasks' results, \
not as work you performed yourself.";

/// How much of one child's summary travels. Anything longer belongs behind `task.read`, and
/// the parent's window is shared with everything else this turn is carrying.
const CHILD_SUMMARY_LIMIT: usize = 600;

/// The heading of the coordinate block (F3B C2, §14.3). Fixed text: a block a model cannot
/// recognise gets folded into its own work without attribution.
const PROGRESS_COORDINATE_HEADING: &str = "## Subtasks in flight (coordinates only)";

/// How many coordinate lines travel at most. Four children is the product's own cap; the bound
/// is stated anyway so a store with older rows cannot grow this block without limit.
const PROGRESS_COORDINATE_LINES: usize = 4;

/// Reads a parent turn's finished child results out of the store.
pub struct StoreChildResults {
    store: Store,
}

impl StoreChildResults {
    pub fn new(store: Store) -> StoreChildResults {
        StoreChildResults { store }
    }
}

impl ChildResultSource for StoreChildResults {
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        // No turn, no parent: a scope without a turn id is a caller that has not started
        // one, and answering it would fold results into a request that cannot exist.
        if scope.turn_id.trim().is_empty() {
            return None;
        }
        // F3B C2 (§14.2): the read is **session/branch**-scoped, not turn-scoped. A child that
        // was detached from an earlier turn wrote its result under that turn, so a turn-scoped
        // read left it in the store for ever — the exact gap this task closes. The query keeps
        // another session or branch out (it joins through `turns`), and
        // `context_accepted_at IS NULL` is what makes each `taskId@resultRevision` arrive once:
        // the mark is only written after an answered request.
        let rows = self
            .store
            .task_results_unaccepted_in_scope(&scope.session_id, &scope.branch_id)
            .ok()?;
        if rows.is_empty() {
            return None;
        }
        let mut text = String::from(CHILD_BLOCK_HEADING);
        text.push_str("\n\n");
        text.push_str(CHILD_BLOCK_NOTE);
        let mut refs = Vec::with_capacity(rows.len());
        for row in &rows {
            text.push_str("\n\n");
            text.push_str(&render_line(row));
            refs.push(receipt_of(row));
        }
        Some(ChildAdoption { text, refs })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        let at = pet_kernel::time::now_rfc3339_millis();
        for receipt in refs {
            let Some((task_id, revision)) = receipt.rsplit_once('@') else {
                continue;
            };
            let Ok(revision) = revision.parse::<u64>() else {
                continue;
            };
            // A lost write must not fail the turn: its only cost is that the same result is
            // offered once more, which is the harmless direction. The opposite — marking a
            // result read when the request never arrived — loses the child's work silently.
            let _ = self
                .store
                .task_mark_context_accepted(task_id, revision, &at);
        }
    }

    fn progress_coordinates(&self, scope: &ChildTurnScope) -> Option<String> {
        if scope.session_id.trim().is_empty() || scope.branch_id.trim().is_empty() {
            return None;
        }
        let children = self
            .store
            .task_scoped_children(&scope.session_id, &scope.branch_id)
            .ok()?;
        let mut lines: Vec<String> = Vec::new();
        // Every in-flight child of this conversation, detached included: the parent is the one
        // that has to decide what to do next, and it cannot decide about work it cannot see.
        for child in children.iter() {
            if !matches!(child.state.as_str(), "spawned" | "running" | "queued") {
                continue;
            }
            // The child's own stream high-watermark is a real, durable coordinate: it is what a
            // `task.read`/event fetch would continue from. Recomputed the same way the service
            // derives it, so this line never invents a number.
            let branch = crate::tasks::model::namespaced_child_id(
                "branch",
                &child.child_session_id,
                &child.task_id,
            );
            let sequence = self
                .store
                .high_watermark(&child.child_session_id, &branch)
                .unwrap_or(0);
            let revision = self
                .store
                .task_results(&child.parent_turn_id)
                .ok()
                .and_then(|rows| {
                    rows.iter()
                        .filter(|row| row.task_id == child.task_id)
                        .map(|row| row.result_revision)
                        .max()
                })
                .unwrap_or(0);
            lines.push(format!(
                "- `{}` · {} · lastEventSeq {} · resultRevision {}",
                child.task_id, child.state, sequence, revision
            ));
            if lines.len() >= PROGRESS_COORDINATE_LINES {
                break;
            }
        }
        if lines.is_empty() {
            return None;
        }
        let mut text = String::from(PROGRESS_COORDINATE_HEADING);
        text.push('\n');
        text.push_str(&lines.join("\n"));
        Some(text)
    }

    fn still_running(&self, scope: &ChildTurnScope) -> u64 {
        if scope.turn_id.trim().is_empty() {
            return 0;
        }
        let Ok(children) = self.store.task_children(&scope.turn_id) else {
            // A read that failed is not a child that is running: the closing wait must not
            // be paid on the strength of an error.
            return 0;
        };
        children
            .iter()
            // F3B Task C1: a **detached** child is exactly the one the parent's normal end does
            // not wait for. It is still running, still spending the shared pool, and still a
            // child of this turn — what changes is that the closing wait is not paid for it.
            // The flag is the durable column, so this is the same fact the parent's finish is
            // judged on, not a second copy of it.
            .filter(|child| !child.detached)
            .filter(|child| matches!(child.state.as_str(), "spawned" | "running"))
            .count() as u64
    }
}

fn receipt_of(row: &TaskResultRow) -> String {
    format!("{}@{}", row.task_id, row.result_revision)
}

fn render_line(row: &TaskResultRow) -> String {
    format!(
        "- `{}` (revision {}, {}/{}, merged into the workspace: {}): {}\n  details: `task.read` with `{}`",
        row.task_id,
        row.result_revision,
        row.kind,
        row.verification_state,
        if row.consumed_at.is_some() {
            "yes"
        } else {
            "no"
        },
        elide(&row.summary),
        row.result_ref,
    )
}

/// Truncates on a character boundary, so a summary with a multi-byte character in it stays
/// valid UTF-8 (a byte slice here would panic on the real summaries this project produces).
fn elide(text: &str) -> String {
    let trimmed = text.trim();
    if trimmed.chars().count() <= CHILD_SUMMARY_LIMIT {
        return trimmed.to_string();
    }
    let mut out: String = trimmed.chars().take(CHILD_SUMMARY_LIMIT).collect();
    out.push('…');
    out
}
