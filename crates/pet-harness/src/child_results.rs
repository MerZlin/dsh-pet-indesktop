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

use pet_kernel::ports::{ChildAdoption, ChildPending, ChildResultSource, ChildTurnScope};
use pet_store::{Store, TaskResultRow};

/// The heading the parent model reads.
///
/// Fixed text, and it names the block as the assistant's own subtasks: a model that could
/// not recognise the block would either treat it as something the user said or fold it into
/// its own work without attribution.
const CHILD_BLOCK_HEADING: &str = "## Results from the subtasks you spawned";

/// What the heading is followed by. One sentence, because the alternative — letting the
/// model guess what the block is for — produces both "I did this myself" and "I will now
/// repeat everything the child said".
const CHILD_BLOCK_NOTE: &str = "\
These are results of child tasks from this conversation, including earlier turns and results \
inherited through a fork. Each line names its source turn and run, its inheritance and its \
recorded merge state; it is a summary of the child's own work. Call `task.read` with the \
arguments on its details line to see the full result. Report them as your subtasks' results, \
not as work you performed yourself.";

pub(crate) const UNAVAILABLE_CHILD_RESULTS_HEADING: &str =
    "## Subtask results temporarily unavailable";

/// How much of one child's summary travels. Anything longer belongs behind `task.read`, and
/// the parent's window is shared with everything else this turn is carrying.
const CHILD_SUMMARY_LIMIT: usize = 600;

/// The token budget **one request** may spend on the async-input block.
///
/// The block used to be "everything unread", which is not a policy that survives a busy
/// session: a request that carries more than the window is refused, the same block is offered
/// again, and the turn makes no progress while the queue never drains. So a page is bounded,
/// and the facts it does not fit are named as pending for the next request instead.
///
/// The number is a share of the window, not a share of the conversation: it is small enough to
/// sit beside the system prompt, the tool declarations and the user's own message on a window
/// of a few thousand tokens, which is what keeps "real user input first" true when a child
/// has written a lot. Measured with [`pet_context::estimate_tokens`], the same estimator the
/// prompt assembler charges the block against.
pub const ASYNC_ADOPTION_TOKEN_BUDGET: u64 = 1_200;

/// The remaining budget of one page of async inputs, shared by every lane of one request.
///
/// Lanes take from it in the order the block is rendered, so a request that carries task
/// results, exec terminals and messages divides one budget instead of three.
#[derive(Clone, Copy, Debug)]
pub struct PageBudget {
    remaining: u64,
    deferred: usize,
}

impl PageBudget {
    pub fn new(tokens: u64) -> PageBudget {
        PageBudget {
            remaining: tokens,
            deferred: 0,
        }
    }

    pub fn remaining(&self) -> u64 {
        self.remaining
    }

    /// Facts this page had to leave for a later request.
    pub fn deferred(&self) -> usize {
        self.deferred
    }

    pub fn defer(&mut self, facts: usize) {
        self.deferred = self.deferred.saturating_add(facts);
    }

    /// Takes `tokens` from the page. Every caller decides *whether* a fact fits first, so a
    /// charge never silently drops it.
    pub fn charge(&mut self, tokens: u64) {
        self.remaining = self.remaining.saturating_sub(tokens);
    }
}

/// Renders one lane's first fact so that it fits `budget`, shrinking its body rather than
/// dropping the line.
///
/// The line's fixed part is what names the fact and carries the reference that makes the
/// elision followable, so it is never the part that gives way. `None` means even the fixed
/// part does not fit: the fact has to be deferred, never confirmed with a receipt for a line
/// the model could not read.
pub(crate) fn first_line_that_fits(
    render: &dyn Fn(&str) -> String,
    body: &str,
    budget: u64,
) -> Option<String> {
    let mut cap = body.chars().count();
    loop {
        let candidate: String = body.chars().take(cap).collect();
        let line = render(&candidate);
        if pet_context::estimate_tokens(&line) <= budget {
            return Some(line);
        }
        if cap == 0 {
            return None;
        }
        cap = cap.saturating_sub(cap.div_ceil(4).max(1));
    }
}

/// What a page appends when it had to leave facts behind.
///
/// A paged block that says nothing would read as the whole truth, and the model would plan
/// around facts it was never shown.
pub(crate) fn deferred_note(deferred: usize) -> String {
    if deferred == 0 {
        return String::new();
    }
    format!(
        "\n\n{} more unread item(s) are pending and arrive on a later request (nothing was \
         dropped).",
        deferred
    )
}

/// The least a lane can show and still be worth a line: one fact's fixed part plus a sliver of
/// body. Below this the lane is deferred whole, so a page never spends its last tokens on a
/// heading with no fact under it — a page that shows nothing while facts are pending is
/// indistinguishable from an empty queue.
pub(crate) const MIN_FACT_TOKENS: u64 = 24;

/// What a page keeps back before any lane spends: the separators between lanes and the
/// sentence that says more is on its way. Reserved up front because that sentence is part of
/// the page, so a page that has to say it must still fit its own budget.
pub(crate) fn page_overhead_tokens() -> u64 {
    pet_context::estimate_tokens(&deferred_note(1)) + 8
}

/// The heading of the coordinate block (F3B C2, §14.3). Fixed text: a block a model cannot
/// recognise gets folded into its own work without attribution.
const PROGRESS_COORDINATE_HEADING: &str = "## Subtasks in flight (coordinates only)";

/// How many coordinate lines travel at most. Four children is the product's own cap; the bound
/// is stated anyway so a store with older rows cannot grow this block without limit.
///
/// This bounds the **prompt block only**. The closing wait's running count and its
/// `quiescence_pending` detail read the same children without this cap: a display limit must
/// not make a turn with five children report four as the whole truth.
const PROGRESS_COORDINATE_LINES: usize = 4;

/// Reads a parent turn's finished child results out of the store.
pub struct StoreChildResults {
    store: Store,
    budget: u64,
}

impl StoreChildResults {
    pub fn new(store: Store) -> StoreChildResults {
        StoreChildResults {
            store,
            budget: ASYNC_ADOPTION_TOKEN_BUDGET,
        }
    }

    /// One request's budget for this lane. Tests set it small to exercise paging; production
    /// keeps the default share of the window.
    pub fn with_token_budget(mut self, tokens: u64) -> StoreChildResults {
        self.budget = tokens;
        self
    }
}

impl ChildResultSource for StoreChildResults {
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        let mut budget = PageBudget::new(self.budget.saturating_sub(page_overhead_tokens()));
        let adoption = self.adopted_within(scope, &mut budget);
        adoption.map(|adoption| ChildAdoption {
            text: format!("{}{}", adoption.text, deferred_note(budget.deferred())),
            refs: adoption.refs,
        })
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        if scope.session_id.trim().is_empty()
            || scope.branch_id.trim().is_empty()
            || scope.turn_id.trim().is_empty()
        {
            return;
        }
        let at = pet_kernel::time::now_rfc3339_millis();
        for receipt in refs {
            let Some((task_id, revision)) = receipt.rsplit_once('@') else {
                continue;
            };
            if task_id.trim().is_empty() {
                continue;
            }
            let Ok(revision) = revision.parse::<u64>() else {
                continue;
            };
            // A lost write must not fail the turn: its only cost is that the same result is
            // offered once more, which is the harmless direction. The opposite — marking a
            // result read when the request never arrived — loses the child's work silently.
            let _ = self.store.task_accept_result_in_scope(
                &scope.session_id,
                &scope.branch_id,
                &scope.turn_id,
                task_id,
                revision,
                &at,
            );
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
            let (sequence, revision) = self.coordinates_of(child);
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
        self.running_children(scope).len() as u64
    }

    fn pending_children(&self, scope: &ChildTurnScope) -> Vec<ChildPending> {
        self.running_children(scope)
            .into_iter()
            .map(|child| {
                let (last_event_seq, result_revision) = self.coordinates_of(&child);
                ChildPending {
                    task_id: child.task_id.clone(),
                    phase: child.state.clone(),
                    last_event_seq,
                    result_revision,
                }
            })
            .collect()
    }
}

impl StoreChildResults {
    /// The non-detached children of this turn that have not reached a terminal row yet.
    ///
    /// F3B Task C1: a **detached** child is exactly the one the parent's normal end does not
    /// wait for. It is still running, still spending the shared pool, and still a child of
    /// this turn — what changes is that the closing wait is not paid for it. The flag is the
    /// durable column, so this is the same fact the parent's finish is judged on, not a
    /// second copy of it.
    fn running_children(&self, scope: &ChildTurnScope) -> Vec<pet_store::TaskChildRow> {
        if scope.turn_id.trim().is_empty() {
            return Vec::new();
        }
        let Ok(children) = self.store.task_children(&scope.turn_id) else {
            // A read that failed is not a child that is running: the closing wait must not
            // be paid on the strength of an error.
            return Vec::new();
        };
        children
            .into_iter()
            .filter(|child| {
                crate::tasks::service::delivery::must_join_before_delivery(
                    child.detached,
                    &child.state,
                )
            })
            .collect()
    }

    /// The child's own stream high-watermark and latest result revision: real, durable
    /// coordinates that `task.read`/event fetch would continue from. Recomputed the same way
    /// the service derives them, so a line never invents a number.
    fn coordinates_of(&self, child: &pet_store::TaskChildRow) -> (u64, u64) {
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
        (sequence, revision)
    }
}

fn receipt_of(row: &TaskResultRow) -> String {
    format!("{}@{}", row.task_id, row.result_revision)
}

impl StoreChildResults {
    /// This lane's page of unread results, charged to `budget`.
    ///
    /// Paging is **not** a cursor. The ledger is read as it is (durable order), the page takes
    /// the prefix that fits, and the loop accepts exactly the receipts it showed after the
    /// request is answered — so the next call sees the same ledger with that prefix marked,
    /// and the page that follows is the next one. A cursor kept in memory would lose its place
    /// on a restart, and a page marked at offer time would lose a child's result to one failed
    /// request.
    pub(crate) fn adopted_within(
        &self,
        scope: &ChildTurnScope,
        budget: &mut PageBudget,
    ) -> Option<ChildAdoption> {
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
        let rows = match self
            .store
            .task_results_unaccepted_in_scope(&scope.session_id, &scope.branch_id)
        {
            Ok(rows) => rows,
            Err(error) => {
                return Some(ChildAdoption {
                    text: format!(
                        "{UNAVAILABLE_CHILD_RESULTS_HEADING}\n\nThe durable subtask results could not be read ({error}). No result is reported as empty or complete, nothing was marked read, and the next request tries again."
                    ),
                    refs: Vec::new(),
                });
            }
        };
        if rows.is_empty() {
            return None;
        }
        let mut text = String::from(CHILD_BLOCK_HEADING);
        text.push_str("\n\n");
        text.push_str(CHILD_BLOCK_NOTE);
        let heading = pet_context::estimate_tokens(&text);
        if budget.remaining() < heading + MIN_FACT_TOKENS {
            // No room for a heading plus one result: leave the lane for the next request rather
            // than spend the page on a block that shows nothing.
            budget.defer(rows.len());
            return None;
        }
        // The first result is the one that may have its body shrunk to fit. Decide that before
        // charging the heading: a fixed part (long id, source turn and the `task.read` handle)
        // that does not fit even with an empty body means the lane is deferred whole, not a
        // line that overruns the page while its receipt is handed back as consumed.
        let first = &rows[0];
        let first_body = elide(&first.summary);
        let render_first = |body: &str| format!("\n\n{}", self.render_line(scope, first, body));
        let full_first = render_first(&first_body);
        let full_first_cost = pet_context::estimate_tokens(&full_first);
        let first_room = budget.remaining().saturating_sub(heading);
        let (first_line, first_cost) = if full_first_cost <= first_room {
            (full_first, full_first_cost)
        } else {
            let minimal_cost = pet_context::estimate_tokens(&render_first(""));
            if minimal_cost > first_room {
                budget.defer(rows.len());
                return None;
            }
            let fitted = first_line_that_fits(&render_first, &first_body, first_room)
                .expect("the minimal result line was checked to fit");
            let cost = pet_context::estimate_tokens(&fitted);
            (fitted, cost)
        };
        budget.charge(heading);
        budget.charge(first_cost);
        text.push_str(&first_line);
        let mut refs = Vec::with_capacity(rows.len());
        refs.push(receipt_of(first));
        for row in &rows[1..] {
            let body = elide(&row.summary);
            let line = format!("\n\n{}", self.render_line(scope, row, &body));
            let cost = pet_context::estimate_tokens(&line);
            if cost <= budget.remaining() {
                budget.charge(cost);
                text.push_str(&line);
                refs.push(receipt_of(row));
                continue;
            }
            budget.defer(rows.len() - refs.len());
            break;
        }
        Some(ChildAdoption { text, refs })
    }

    /// One result line, with the facts a cross-turn or inherited result must not hide: where
    /// it came from (turn/run, and whether a fork inherited it) and whether the workspace
    /// merge really committed (`merge_committed_at`), not merely whether it was claimed.
    fn render_line(&self, scope: &ChildTurnScope, row: &TaskResultRow, summary: &str) -> String {
        let source = self.source_label(scope, row);
        let merged = row.merge_committed_at.is_some();
        let merge_note = if merged {
            ""
        } else if row.merge_claim_at.is_some() || row.consumed_at.is_some() {
            " (a merge claim exists, but no committed merge is recorded)"
        } else {
            " (no merge recorded)"
        };
        let arguments = format!(
            "{{\"taskId\":{},\"revision\":{}}}",
            serde_json::to_string(&row.task_id).unwrap_or_else(|_| "\"\"".to_string()),
            row.result_revision
        );
        format!(
            "- `{}` · {} · revision {} (run {}) · {}/{} · merged into the workspace: {}{}: {}\n  details: `task.read` with `{}` (resultRef `{}`)",
            row.task_id,
            source,
            row.result_revision,
            row.result_revision,
            row.kind,
            row.verification_state,
            if merged { "yes" } else { "no" },
            merge_note,
            summary,
            arguments,
            row.result_ref,
        )
    }

    fn source_label(&self, scope: &ChildTurnScope, row: &TaskResultRow) -> String {
        if row.parent_turn_id == scope.turn_id {
            return format!(
                "source: this turn `{}`, run {}",
                row.parent_turn_id, row.result_revision
            );
        }
        match self.store.turn(&row.parent_turn_id).ok().flatten() {
            Some(turn) if !turn.branch_id.is_empty() && turn.branch_id != scope.branch_id => {
                format!(
                    "source: inherited from branch `{}` via fork (turn `{}`), run {}",
                    turn.branch_id, row.parent_turn_id, row.result_revision
                )
            }
            Some(_) => format!(
                "source: earlier turn `{}` on this branch, run {}",
                row.parent_turn_id, row.result_revision
            ),
            None => format!(
                "source: turn `{}` (branch not recorded), run {}",
                row.parent_turn_id, row.result_revision
            ),
        }
    }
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
