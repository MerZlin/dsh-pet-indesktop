//! Running one reply's read-only tool calls at the same time (P1-9).
//!
//! A model reply may ask for several tools, and the loop has always run them one after
//! another. For writes that is the whole point — the second call must see what the first
//! did. For reads it is only latency: `fs.read` twice is two observations, and the second one
//! does not depend on the first.
//!
//! So the calls a reply makes are grouped: a **contiguous** run of calls that each declare
//! `read_only && concurrent_safe` runs as one batch, and a writer, a non-concurrent-safe tool
//! or an unknown name ends the run. "Contiguous" is the load-bearing word: a reply that asks
//! for read, write, read has three groups, because the second read has to see what the write
//! did. Only a run of two or more is dispatched together, so turning the switch off makes
//! every group a single call and the behaviour is exactly what it was.
//!
//! The batching itself lives in `lib.rs` (it needs the registry and the round's ledger); this
//! module is only the combinator, because `pet-loop` has no `futures` dependency and adding
//! one crate for twenty lines is a cost every build of this workspace would pay.
//!
//! What a batch does **not** change: every call still writes its own `tool_call`, its own
//! intent, its own permission decision, its own `authorized`/`started` transitions and its own
//! `tool_result`. The records of one call are complete and in order; what moves is only how
//! two independent calls' records interleave. And a failure of one is not propagated: an
//! execution that comes back failed is an outcome to record, not an error that stops the
//! batch, so the sibling calls still run and still report.

use std::future::Future;
use std::pin::Pin;
use std::task::Poll;

use pet_kernel::ports::{ToolCallDraft, ToolRegistry};

use crate::LoopConfig;

/// One future whose result may arrive in any order.
///
/// `Send` because this is exactly what [`pet_kernel::ports::BoxFut`] is: the futures handed in
/// are tool `execute` calls, and a batch must be able to name them with the type the port
/// already returns rather than boxing each one twice.
pub type Pending<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Whether one call of a reply may share a dispatch group with its neighbours.
///
/// Tools whose `read_only && concurrent_safe` declaration does not match their implementation,
/// so parallel batching refuses them even though the descriptor says yes.
///
/// * `task.respond` persists a structured message to the task store and wakes the coordinator's
///   wait (`TaskControl::respond` → `respond_child`), a side effect dressed as a read.
/// * `doc.read` reads and rewrites a process-wide continuation cursor keyed by
///   `(session, branch, canonical path)` (`pending_worker_cursors`), so two calls on the same
///   document would compute their resume point from the same snapshot and overwrite each other.
///
/// Excluded here rather than by changing `pet-tools` so the declarations and tools stay owned
/// by their crate; removing an entry is safe once the underlying behaviour is fixed.
pub const EXCLUDED_CONCURRENT_DECLARATIONS: &[&str] = &["task.respond", "doc.read"];

/// Four different facts answer `false`, and none of them is a batch: the switch is off (every
/// call is its own group), the name is not registered (its refusal has to be recorded in the
/// call's own place), the tool declared that it either writes or cannot run beside itself, or
/// its declaration is in [`EXCLUDED_CONCURRENT_DECLARATIONS`].
pub fn batchable(config: &LoopConfig, tools: &ToolRegistry, draft: &ToolCallDraft) -> bool {
    config.parallel_read_only
        && !EXCLUDED_CONCURRENT_DECLARATIONS.contains(&draft.tool_name.as_str())
        && tools
            .get(&draft.tool_name)
            .map(|tool| {
                let descriptor = tool.descriptor();
                descriptor.read_only && descriptor.concurrent_safe
            })
            .unwrap_or(false)
}

/// The groups a reply's calls are dispatched in, as index ranges of `drafts`.
///
/// A group is a **contiguous** run of calls that are each `read_only && concurrent_safe` —
/// contiguous because the reply's order is the model's own statement about what depends on
/// what. Read, write, read is three groups: the second read has to see the write.
///
/// With the switch off every group holds exactly one call, so the round dispatches them
/// one at a time, in the order they were asked for.
pub fn dispatch_groups(
    config: &LoopConfig,
    tools: &ToolRegistry,
    drafts: &[ToolCallDraft],
) -> Vec<std::ops::Range<usize>> {
    let mut groups = Vec::new();
    let mut index = 0;
    while index < drafts.len() {
        let mut end = index + 1;
        if batchable(config, tools, &drafts[index]) {
            while end < drafts.len() && batchable(config, tools, &drafts[end]) {
                end += 1;
            }
        }
        groups.push(index..end);
        index = end;
    }
    groups
}

/// Polls every future until it is ready, then answers in **input order**.
///
/// Two properties the caller depends on:
///
/// * every future is polled, and none of them can prevent another from finishing — a failure
///   here is a value (`T`), not an `Err`, so there is nothing to short-circuit on;
/// * the results come back in the order the futures were given, so the caller can zip them
///   with the calls they belong to. A `Vec` that came back in completion order would pair a
///   result with the wrong operation id, which is the one mistake this whole batch exists to
///   avoid.
pub async fn join_all<'a, T>(futures: Vec<Pending<'a, T>>) -> Vec<T> {
    let mut futures = futures;
    let mut results: Vec<Option<T>> = (0..futures.len()).map(|_| None).collect();
    std::future::poll_fn(|context| {
        let mut waiting = false;
        for (index, future) in futures.iter_mut().enumerate() {
            // A future that already answered is never polled again: a completed generator
            // panics when it is resumed, and its answer is already in the slot.
            if results[index].is_some() {
                continue;
            }
            match future.as_mut().poll(context) {
                Poll::Ready(value) => results[index] = Some(value),
                Poll::Pending => waiting = true,
            }
        }
        if waiting {
            Poll::Pending
        } else {
            Poll::Ready(())
        }
    })
    .await;
    results
        .into_iter()
        .map(|result| result.expect("every future was polled to completion"))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};

    /// Proves the calls really overlap: each future records its start, yields (which is the
    /// only way another future can run), then records its end. Sequential execution logs
    /// `start a, end a, start b, end b`; concurrent execution logs both starts first.
    #[tokio::test]
    async fn two_futures_overlap_instead_of_taking_turns() {
        let log: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let future_for = |label: &'static str| {
            let log = Arc::clone(&log);
            let pending: Pending<'_, &'static str> = Box::pin(async move {
                log.lock().unwrap().push(format!("start {label}"));
                tokio::task::yield_now().await;
                log.lock().unwrap().push(format!("end {label}"));
                label
            });
            pending
        };
        let results = join_all(vec![future_for("a"), future_for("b")]).await;
        assert_eq!(results, vec!["a", "b"], "results keep the input order");
        let log = log.lock().unwrap().clone();
        assert_eq!(
            log,
            vec!["start a", "start b", "end a", "end b"],
            "both calls have to be in flight before either finishes: {log:?}"
        );
    }

    /// The result order is the input order even when completion order is the reverse — the
    /// property that keeps a result paired with its own operation id.
    #[tokio::test]
    async fn results_keep_the_input_order_when_they_finish_out_of_order() {
        let slow: Pending<'_, &'static str> = Box::pin(async {
            tokio::task::yield_now().await;
            tokio::task::yield_now().await;
            "slow"
        });
        let fast: Pending<'_, &'static str> = Box::pin(async { "fast" });
        assert_eq!(join_all(vec![slow, fast]).await, vec!["slow", "fast"]);
    }

    #[tokio::test]
    async fn an_empty_batch_is_a_no_op() {
        let empty: Vec<Pending<'_, u8>> = Vec::new();
        assert!(join_all(empty).await.is_empty());
    }
}
