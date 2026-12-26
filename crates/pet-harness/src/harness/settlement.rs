use std::collections::HashMap;
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};

use pet_kernel::Identity;
#[path = "claim_state.rs"]
mod claim_state;
pub(crate) use claim_state::Attempt as RunningTurn;
use claim_state::Recovery;
use pet_store::Store;
use serde_json::json;

use crate::{Harness, HarnessInner};

#[cfg(debug_assertions)]
#[path = "stop_test_boundary.rs"]
pub(crate) mod test_boundary;

/// The pause between late-settlement attempts, multiplied by the attempt number up to
/// 6 and then held there (100 ms … 600 ms).
///
/// Short because the wait is dominated by the store's own retry (`busy_timeout` 5 s per
/// attempt); this only keeps the loop from hammering a store that is already refusing.
const LATE_SETTLEMENT_BACKOFF_MS: u64 = 100;

/// Removes a turn's own claim when its task ends, unless the claim is still waiting
/// for proof of quiescence.
pub(crate) struct RunningTurnGuard {
    pub(crate) harness: Harness,
    pub(crate) key: String,
    pub(crate) turn_id: String,
}

impl Drop for RunningTurnGuard {
    fn drop(&mut self) {
        if let Ok(mut running) = self.harness.inner.settlement.running.lock() {
            let releasable = running
                .get_mut(&self.key)
                .filter(|turn| turn.active.turn_id == self.turn_id)
                .is_some_and(|turn| {
                    turn.goal_held = false;
                    turn.takeable()
                });
            if releasable {
                running.remove(&self.key);
            }
        }
    }
}

#[derive(Default, Clone)]
pub(crate) struct Settlement {
    running: Arc<Mutex<HashMap<String, RunningTurn>>>,
    /// All branch entry points share this harness's journal. Retain a handle only
    /// if a read failed and the next claimant needs to retry it.
    journal: Arc<std::sync::OnceLock<Store>>,
    /// The settlements this process still owes, and the worker that owns each one.
    ///
    /// One entry per claim is what keeps **one writer** on an attempt: a successor is armed
    /// only after its predecessor's task has finished, and `spawn_recovery` refuses to arm a
    /// second worker while one is live.
    resumes: Arc<Mutex<HashMap<(String, String), ResumeEntry>>>,
    /// The process-wide watchdog that re-arms a worker that ended without settling, and the
    /// flag that makes it one task rather than one per owed claim.
    watchdog: Arc<Mutex<Option<tokio::task::JoinHandle<()>>>>,
    /// The reviews in flight per branch, keyed by the turn each belongs to.
    ///
    /// A goal review runs **after** its turn's terminal: the claim is sealed (often gone) and
    /// a new turn may already own the branch, so the claim is not a handle a stop can use. This
    /// registry is. The outer key is `session:branch`; the inner key is the turn, so two
    /// reviews that overlap on one branch (a review from a turn whose claim has been released,
    /// and the next turn's) are two entries, not one slot that the later one silently takes.
    ///
    /// Each entry also carries the registration **instance**: a guard removes only the entry it
    /// installed, so a stale guard that outlives its own registration cannot delete the newer
    /// one for the same turn.
    reviews: Arc<ReviewRegistrations>,
    /// The next registration instance. Never reused, so identity comparison is exact.
    review_instance: Arc<std::sync::atomic::AtomicU64>,
}

/// The registry's shape, spelled once: a branch holds its reviews, keyed by turn.
type ReviewRegistrations =
    Mutex<std::collections::BTreeMap<String, std::collections::BTreeMap<String, RegisteredReview>>>;

/// One review in flight, as the stop path sees it.
///
/// `instance` names this registration; the guard compares it so a stale guard cannot remove a
/// newer registration for the same turn.
struct RegisteredReview {
    token: pet_kernel::CancelToken,
    instance: u64,
}

/// Keeps one review registered for exactly as long as it runs.
///
/// Dropping it (normal return, `?`, panic, or a dropped future) removes the entry, so a later
/// stop cannot cancel a review that is no longer there. It removes only its **own** entry: a
/// review from a newer turn on the same branch is left alone, and a newer registration for the
/// same turn is left alone too (the instance is compared).
pub(crate) struct ReviewRegistration {
    reviews: Arc<ReviewRegistrations>,
    key: String,
    turn_id: String,
    instance: u64,
    token: pet_kernel::CancelToken,
    closed: std::sync::atomic::AtomicBool,
}

impl ReviewRegistration {
    /// Closes the stop entry and answers whether a stop had landed by the moment it closed.
    ///
    /// This is the review's **serialization point** with `request_stop`: both take the registry
    /// lock, so a stop either cancelled the token before this call (and this call sees it) or
    /// arrives afterwards and finds no entry — it cannot slip between "the last cancellation
    /// check" and "the entry is gone". Removing only our own instance is what keeps a
    /// re-registered review (same turn, new instance) cancellable.
    pub(crate) fn close(&self) -> bool {
        use std::sync::atomic::Ordering;
        if !self.closed.swap(true, Ordering::SeqCst) {
            if let Ok(mut reviews) = self.reviews.lock() {
                let ours = reviews.get_mut(&self.key).is_some_and(|turns| {
                    if turns
                        .get(&self.turn_id)
                        .is_some_and(|review| review.instance == self.instance)
                    {
                        turns.remove(&self.turn_id);
                        true
                    } else {
                        false
                    }
                });
                if ours && reviews.get(&self.key).is_some_and(|turns| turns.is_empty()) {
                    reviews.remove(&self.key);
                }
                // Read under the lock, like `request_stop` writes under it.
                return self.token.is_cancelled();
            }
        }
        self.token.is_cancelled()
    }
}

impl Drop for ReviewRegistration {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

/// What scheduling a turn's finishing sweep did.
///
/// `NoRuntime` is not a success: the sweep could not be handed to a runtime, so nothing may
/// record it as done. A guard cannot retry from `Drop`, which is why the answer is reported
/// instead of being folded into a boolean.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SweepSchedule {
    /// The sweep was handed to the runtime.
    Scheduled,
    /// The turn never created a pool, so there was nothing to sweep.
    NothingToSweep,
    /// No runtime: the sweep could not be scheduled at all.
    NoRuntime,
}

/// The runtime a sweep needs, or the reason there is none.
///
/// Split out so "no runtime" stays a reportable fact: a dropped guard cannot retry the sweep, and
/// it must not look like one that ran.
fn sweep_target() -> Result<tokio::runtime::Handle, SweepSchedule> {
    tokio::runtime::Handle::try_current().map_err(|_| SweepSchedule::NoRuntime)
}

/// The one end an ordinary turn gets: its finishing sweep, then its budget pool.
///
/// The two halves used to be owned by two places — [`Settlement::settle_child_tasks`] here and
/// `end_turn` at the entry point — so any exit that skipped the second one (a panic in the review
/// that runs *after* the terminal, a dropped future) left the parent pool behind while the sweep
/// was still scheduled. One guard, one owner: the normal path consumes it with
/// [`OrdinaryTurnLifetime::finish`], and every other exit — an error, a panic, a dropped future —
/// reaches the same two calls from `Drop`, in the same order. The sweep itself is unchanged.
pub(crate) struct OrdinaryTurnLifetime {
    tasks: Arc<crate::tasks::TaskService>,
    turn_id: String,
    /// Set once the sweep ran or there was nothing to sweep; left `None` after `NoRuntime`.
    swept: Option<SweepSchedule>,
    ended: bool,
}

impl OrdinaryTurnLifetime {
    pub(crate) fn new(
        tasks: Arc<crate::tasks::TaskService>,
        turn_id: String,
    ) -> OrdinaryTurnLifetime {
        OrdinaryTurnLifetime {
            tasks,
            turn_id,
            swept: None,
            ended: false,
        }
    }

    /// Sweeps and ends now, and answers what the sweep could do.
    pub(crate) fn finish(mut self) -> SweepSchedule {
        let schedule = self.sweep();
        self.end();
        schedule
    }

    fn sweep(&mut self) -> SweepSchedule {
        if let Some(schedule) = self.swept {
            return schedule;
        }
        let schedule = Settlement::settle_child_tasks(&self.tasks, &self.turn_id);
        // A sweep that never reached the runtime is not recorded as done: nothing here may claim
        // it happened, even though `Drop` has no second chance to schedule it.
        if schedule != SweepSchedule::NoRuntime {
            self.swept = Some(schedule);
        }
        schedule
    }

    fn end(&mut self) {
        if !self.ended {
            self.ended = true;
            self.tasks.end_turn(&self.turn_id);
        }
    }
}

impl Drop for OrdinaryTurnLifetime {
    fn drop(&mut self) {
        let _ = self.sweep();
        self.end();
    }
}

/// What one settlement worker owes: the facts the accepted stop produced.
///
/// Everything here was decided before the first attempt — the token that carries the reason
/// and the request time, the sealed cancelled batch, the cause this process first saw — so
/// a successor worker hands those facts over instead of choosing new ones. The fields travel
/// together because they are one request, and `run_worker` is their only reader.
#[derive(Clone)]
struct WorkerContext {
    identity: Identity,
    turn_id: String,
    key: String,
    cause: pet_loop::recovery::SettlementCause,
    goal_attempt: bool,
    detail: String,
    steering: Option<Arc<pet_loop::SharedSteering>>,
    cancelled_batch: Option<Vec<pet_store::NewEvent>>,
    cancel: pet_kernel::CancelToken,
    owned: bool,
}

/// What one owed settlement needs to arm its worker again.
///
/// The process handle is kept apart from `context`: it is only used to prove the harness is
/// still alive, while every attempt writes from the facts the context holds.
#[derive(Clone)]
struct Resume {
    inner: std::sync::Weak<HarnessInner>,
    context: WorkerContext,
}

#[cfg(test)]
#[derive(Default)]
struct WorkerExecution {
    active: std::sync::atomic::AtomicUsize,
    maximum: std::sync::atomic::AtomicUsize,
    started: std::sync::atomic::AtomicUsize,
    exited: std::sync::atomic::AtomicUsize,
    changed: tokio::sync::Notify,
}

struct ResumeEntry {
    plan: Resume,
    worker: tokio::task::JoinHandle<()>,
    #[cfg(test)]
    execution: Arc<WorkerExecution>,
}

#[cfg(test)]
struct WorkerExecutionGuard(Arc<WorkerExecution>);

#[cfg(test)]
impl WorkerExecution {
    fn enter(self: &Arc<Self>) -> WorkerExecutionGuard {
        use std::sync::atomic::Ordering;
        let current = self.active.fetch_add(1, Ordering::SeqCst) + 1;
        self.maximum.fetch_max(current, Ordering::SeqCst);
        self.started.fetch_add(1, Ordering::SeqCst);
        self.changed.notify_one();
        WorkerExecutionGuard(self.clone())
    }
}

#[cfg(test)]
impl Drop for WorkerExecutionGuard {
    fn drop(&mut self) {
        self.0
            .active
            .fetch_sub(1, std::sync::atomic::Ordering::SeqCst);
        self.0.exited.fetch_add(1, Ordering::SeqCst);
        self.0.changed.notify_one();
    }
}

impl Resume {
    /// Starts the worker for this plan, or `None` when the harness itself is gone (in which
    /// case the store's startup settlement, not this process, owns the turn).
    fn arm(
        &self,
        #[cfg(test)] execution: Arc<WorkerExecution>,
    ) -> Option<tokio::task::JoinHandle<()>> {
        let harness = Harness {
            inner: self.inner.upgrade()?,
        };
        let context = self.context.clone();
        Some(tokio::spawn(async move {
            #[cfg(test)]
            let _execution_guard = execution.enter();
            Settlement::run_worker(harness, context).await
        }))
    }
}

pub(crate) struct Branch<'a> {
    key: String,
    claims: std::sync::MutexGuard<'a, HashMap<String, RunningTurn>>,
}

impl Branch<'_> {
    pub(crate) fn current(&self) -> Option<&RunningTurn> {
        self.claims.get(&self.key)
    }

    pub(crate) fn session_active(&self, session: &str) -> bool {
        let prefix = format!("{session}:branch:");
        self.claims
            .iter()
            .any(|(key, turn)| key.starts_with(&prefix) && turn.active())
    }

    pub(crate) fn install(&mut self, turn: RunningTurn) {
        self.claims.insert(self.key.clone(), turn);
    }
}

impl Settlement {
    pub(crate) fn commit_port(
        &self,
        identity: &Identity,
    ) -> impl Fn(
        &Identity,
        pet_kernel::event::TerminalState,
        &[pet_store::NewEvent],
    ) -> pet_loop::SealDecision
           + Send
           + Sync
           + 'static {
        let owner = self.clone();
        let identity = identity.clone();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let attempt = self
            .branch(&key)
            .current()
            .filter(|turn| identity.turn_id.as_ref() == Some(&turn.active.turn_id))
            .map(|turn| Arc::clone(&turn.active.ended));
        move |candidate, state, batch| {
            use pet_kernel::event::TerminalState;
            use pet_loop::SealDecision;
            if candidate != &identity {
                return SealDecision::NotOwner;
            }
            let mut running = owner.running.lock().expect("running lock");
            let Some(turn) = running.get_mut(&key).filter(|turn| {
                turn.open()
                    && attempt
                        .as_ref()
                        .is_some_and(|id| Arc::ptr_eq(id, &turn.active.ended))
            }) else {
                return SealDecision::NotOwner;
            };
            if state != TerminalState::Cancelled && turn.active.cancel.is_cancelled() {
                return SealDecision::MustCancel;
            }
            turn.sealed = true;
            if state == TerminalState::Cancelled {
                turn.cancelled_batch = Some(batch.to_vec());
            }
            drop(running);
            #[cfg(debug_assertions)]
            test_boundary::reach("sealed", &identity);
            SealDecision::Sealed
        }
    }

    /// Registers the review one turn is about to run, so a stop can reach it after the turn's
    /// terminal has been sealed. The returned guard must live for exactly the review.
    pub(crate) fn register_review(
        &self,
        key: &str,
        turn_id: &str,
        token: pet_kernel::CancelToken,
    ) -> ReviewRegistration {
        let instance = self
            .review_instance
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
            + 1;
        self.reviews
            .lock()
            .expect("review registry")
            .entry(key.to_owned())
            .or_default()
            .insert(
                turn_id.to_owned(),
                RegisteredReview {
                    token: token.clone(),
                    instance,
                },
            );
        ReviewRegistration {
            reviews: Arc::clone(&self.reviews),
            key: key.to_owned(),
            turn_id: turn_id.to_owned(),
            instance,
            token,
            closed: std::sync::atomic::AtomicBool::new(false),
        }
    }

    /// Cancels the review registered for exactly this turn, **inside** the registry lock.
    ///
    /// The lookup and the cancel are one critical section on purpose: a token handed out and
    /// cancelled later could belong to a different registration by the time it is used. `None`
    /// means no review is registered for that turn, and the caller falls through to the claim.
    fn cancel_registered_review(
        &self,
        key: &str,
        turn_id: &str,
        reason: &str,
        requested_at: &str,
    ) -> Option<bool> {
        let reviews = self.reviews.lock().ok()?;
        let review = reviews.get(key)?.get(turn_id)?;
        Some(review.token.cancel(reason, requested_at))
    }

    /// Cancels every review registered on one branch, in **one** critical section.
    ///
    /// A stop that names no turn is a stop of the branch: every review in flight is cancelled,
    /// not only whichever turn sorts first. The whole traversal happens under the registry lock,
    /// so a review registered afterwards (a new turn's) is not in the set this stop reaches.
    /// The answer names the first turn — deterministic, and the turn the single-slot lookup used
    /// to name — with whether **any** of these cancellations was the first request.
    fn cancel_registered_reviews(
        &self,
        key: &str,
        reason: &str,
        requested_at: &str,
    ) -> Option<(String, bool)> {
        let reviews = self.reviews.lock().ok()?;
        let registered = reviews.get(key)?;
        let mut first = false;
        for review in registered.values() {
            first |= review.token.cancel(reason, requested_at);
        }
        registered
            .keys()
            .next()
            .cloned()
            .map(|turn_id| (turn_id, first))
    }

    pub(crate) fn request_stop(
        &self,
        identity: &Identity,
        expected: Option<&str>,
        reason: &str,
    ) -> Result<(String, bool), pet_rpc::RpcFault> {
        use pet_rpc::{RpcCode, RpcFault};
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let requested_at = pet_kernel::time::now_rfc3339_millis();
        // A review in flight outlives the claim: the terminal is sealed (and often the claim is
        // gone or replaced) while the reviewer runs. The registered token is the handle.
        let from_review = match expected {
            // A stop that names a turn reaches exactly that turn's review, and is answered by it:
            // the claim may already belong to a newer turn, which this request did not name.
            Some(turn_id) => {
                match self.cancel_registered_review(&key, turn_id, reason, &requested_at) {
                    Some(first) => return Ok((turn_id.to_owned(), first)),
                    None => None,
                }
            }
            // A stop that names no turn is a stop of the branch, so **every** review in flight is
            // cancelled in one critical section (see `cancel_registered_reviews`). A review
            // registered afterwards belongs to a new turn and is left alone.
            None => self.cancel_registered_reviews(&key, reason, &requested_at),
        };
        let mut running = self.branch(&key);
        let Some(turn) = running.claims.get_mut(&key).filter(|turn| turn.active()) else {
            // Nothing holds the branch; the reviews this stop cancelled are the whole answer.
            return from_review.ok_or_else(|| {
                RpcFault::new(
                    RpcCode::NotAttached,
                    "no turn is running for this session/branch",
                )
            });
        };
        let id = turn.active.turn_id.clone();
        if let Some(expected) = expected.filter(|expected| *expected != id.as_str()) {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "the turn this request names is not running for this session/branch",
            )
            .with_data(json!({"requestedTurnId": expected, "runningTurnId": id})));
        }
        if !turn.open() {
            return from_review.ok_or_else(|| {
                RpcFault::new(
                    RpcCode::NotAttached,
                    "the turn is committing its terminal result",
                )
            });
        }
        turn.active.cancel.cancel(reason, &requested_at);
        Ok((id, !std::mem::replace(&mut turn.stop_cascaded, true)))
    }
    pub(crate) fn request_prompt_stop(
        &self,
        store: &Store,
        identity: &Identity,
        token: &pet_kernel::CancelToken,
    ) -> Option<String> {
        let id = identity.turn_id.as_deref()?;
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = self.branch(&key);
        let at = pet_kernel::time::now_rfc3339_millis();
        // Both start and this check run under the branch lock. A row means installation has
        // happened even if the completed claim was removed; a read error cannot prove absence,
        // so it is treated the same way rather than cancelling a turn whose own writer holds
        // the store.
        let installed = store.turn(id).map_or(true, |row| {
            row.is_some_and(|row| {
                row.session_id == identity.session_id && row.branch_id == identity.branch_id
            })
        });
        match running
            .claims
            .get_mut(&key)
            .filter(|turn| turn.active.turn_id == id)
        {
            Some(turn) if turn.open() => {
                turn.active.cancel.cancel("user_stop", &at);
                if !std::mem::replace(&mut turn.stop_cascaded, true) {
                    return Some(id.to_owned());
                }
            }
            None if !installed => {
                token.cancel("user_stop", &at);
            }
            _ => {}
        }
        None
    }

    pub(crate) fn branch<'a>(&'a self, key: &str) -> Branch<'a> {
        let mut claims = self.running.lock().expect("running lock");
        if let Some(turn) = claims
            .get_mut(key)
            .filter(|turn| !turn.active() && turn.journal_unreadable)
        {
            if let Some(store) = self.journal.get() {
                self.refresh_journal(store, turn);
            }
        }
        Branch {
            key: key.to_owned(),
            claims,
        }
    }

    /// Returns only a claim whose terminal has not been published yet.
    ///
    /// A retained claim is still meaningful for quiescence, but it is not an execution
    /// consumer: RPC duplicate checks and steering must not mistake it for a live turn.
    pub(crate) fn active_turn(&self, session: &str, branch: &str) -> Option<String> {
        // A read of the branch is also the fallback takeover point: if the watchdog is gone,
        // the next client that asks "is a turn running?" is what re-arms a finished worker.
        self.rearm_finished();
        self.running.lock().ok().and_then(|running| {
            running
                .get(&format!("{session}:{branch}"))
                .filter(|turn| turn.active())
                .map(|turn| turn.active.turn_id.clone())
        })
    }

    pub(crate) fn active_parents(&self) -> Vec<claim_state::ActiveTurn> {
        self.running
            .lock()
            .expect("running lock")
            .values()
            .filter(|turn| turn.active() && !turn.active.cancel.is_cancelled())
            .map(|turn| turn.active.clone())
            .collect()
    }

    pub(crate) fn active_scope(&self) -> Option<String> {
        self.running
            .lock()
            .ok()?
            .iter()
            .find(|(_, turn)| turn.active())
            .map(|(scope, _)| scope.clone())
    }

    pub(crate) fn claim_quiescence(
        &self,
        session: &str,
        branch: &str,
        turn_id: &str,
    ) -> Option<bool> {
        let key = format!("{session}:{branch}");
        self.running
            .lock()
            .expect("running lock")
            .get(&key)
            .filter(|turn| turn.active.turn_id == turn_id)
            .map(RunningTurn::takeable)
    }

    /// Marks a turn's claim on its branch as settled, at the moment its terminal is
    /// durable and published. A Goal can still own the branch while its attempt is inactive.
    ///
    /// Called from the display sink, i.e. from inside `emit_batch` right after
    /// `publish_through`, before the transport fanout. A terminal that does not
    /// report unproven quiescence makes the branch available before the task returns.
    ///
    /// `unattributed` is only for an **obligation nothing can name**: a terminal that says
    /// "not quiescent" *and* "an unknown side effect", with no operation in the journal and
    /// no tool result that said so. A terminal that says "not quiescent" for a fact this
    /// process could never attest — an unconfirmed provider stream, an owner that died —
    /// is a record statement, not a local resource lease; holding the branch for it left a
    /// hold with no client-reachable release (B1). The owner's own inability to attest is
    /// still a hold, because the contract hands that turn to the next start.
    pub(crate) fn settle(
        &self,
        store: &Store,
        identity: &Identity,
        execution_quiescent: Option<bool>,
        side_effect_unknown: Option<bool>,
    ) {
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = self.running.lock().expect("running lock");
        let Some(turn) = running
            .get_mut(&key)
            .filter(|turn| identity.turn_id.as_ref() == Some(&turn.active.turn_id))
        else {
            return;
        };
        if turn.active.ended.swap(true, Ordering::SeqCst) {
            return;
        }
        self.refresh_journal(store, turn);
        let owner_could_not_attest = match turn.active.cancel.reason() {
            Some(reason) => !pet_loop::owner_can_attest(&reason),
            // No accepted stop at all: nothing in this process witnessed the stop, so the
            // conservative reading is the owner's, not the operation's.
            None => true,
        };
        turn.unattributed |= execution_quiescent == Some(false)
            && (side_effect_unknown == Some(true) || owner_could_not_attest)
            && turn.unproven.is_empty()
            && turn.stopped.is_empty();
    }

    /// A record of the running turn says its execution was not proven stopped.
    ///
    /// Only an operation-scoped record becomes a hold. A turn-level "not confirmed" carries
    /// no operation id — it is the provider stream or the owner's own destruction, not a
    /// local write this claim could wait for — and `settle` decides that from the terminal's
    /// own facts and the accepted stop's reason. Recording it here as an unattributed
    /// obligation was a hold nothing could reconcile (B1).
    pub(crate) fn note_unproven_quiescence(&self, identity: &Identity) {
        let Some(id) = identity.operation_id.as_deref() else {
            return;
        };
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        if let Ok(mut running) = self.running.lock() {
            if let Some(turn) = running
                .get_mut(&key)
                .filter(|turn| identity.turn_id.as_ref() == Some(&turn.active.turn_id))
            {
                if !turn.stopped.contains(id) {
                    turn.unproven.insert(id.to_owned());
                }
            }
        }
    }

    pub(crate) fn note_execution_quiescent(&self, store: &Store, identity: &Identity) -> bool {
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = self.running.lock().expect("running lock");
        let Some(turn) = running
            .get_mut(&key)
            .filter(|turn| identity.turn_id.as_ref() == Some(&turn.active.turn_id))
        else {
            return false;
        };
        let held = !turn.takeable();
        if let Some(id) = &identity.operation_id {
            if turn.unproven.remove(id) {
                turn.stopped.insert(id.clone());
            }
        } else {
            turn.unattributed = false;
        }
        if held && !turn.active() {
            self.refresh_journal(store, turn);
        }
        held && turn.takeable()
    }

    /// Runs one bounded retention pass off the settling path.
    ///
    /// A settling turn is exactly when the branch has new settled history, so it is
    /// the natural moment to age the log — but it is also the moment a client is
    /// waiting on the next submission, so the pass never runs inline. The pass is
    /// bounded (its own row budget) and reports whether more is owed; the next
    /// settlement point retries, which is how a store drains without ever turning a
    /// turn into an unbounded scan.
    pub(crate) fn reclaim_rewind_retention(store: &Store) {
        if store.retention_policy().is_none() {
            // No declared window: the undo copies are not aged out on a guess.
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            let _ = store.rewind_reclaim();
            return;
        };
        let store = store.clone();
        // Off the settling path, bounded per pass, and a failed pass is not worth
        // failing a finished turn over: the rows and bytes stay, the next settlement
        // point tries again.
        handle.spawn_blocking(move || {
            let _ = store.rewind_reclaim();
        });
    }

    pub(crate) fn prune_retention(store: &Store) {
        if store.retention_policy().is_none() {
            // No window was declared: there is nothing to enforce and no task to spawn.
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            // Called outside a runtime (a synchronous test harness): do the bounded pass
            // inline rather than silently skipping the policy.
            let _ = store.prune();
            return;
        };
        let store = store.clone();
        handle.spawn_blocking(move || {
            // A failed pass is not worth failing a turn over: the store stays correct
            // (nothing is deleted unless the transaction commits), and the next
            // settlement point tries again.
            let _ = store.prune();
        });
    }

    pub(crate) fn finish_settlement_late(harness: Harness, identity: &Identity, detail: String) {
        Self::finish_interrupted(
            harness,
            identity,
            pet_loop::recovery::SettlementCause::StoreBusy,
            false,
            detail,
        );
    }

    pub(crate) fn finish_interrupted(
        harness: Harness,
        identity: &Identity,
        cause: pet_loop::recovery::SettlementCause,
        goal_attempt: bool,
        detail: String,
    ) {
        let _ = Self::spawn_recovery(harness, identity, cause, goal_attempt, detail);
    }

    fn spawn_recovery(
        harness: Harness,
        identity: &Identity,
        cause: pet_loop::recovery::SettlementCause,
        goal_attempt: bool,
        detail: String,
    ) -> Option<tokio::task::AbortHandle> {
        tokio::runtime::Handle::try_current().ok()?;
        let turn_id = identity.turn_id.clone()?;
        let identity = identity.clone();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let settlement = harness.inner.settlement.clone();
        let attempt = (key.clone(), turn_id.clone());
        let mut resumes = settlement.resumes.lock().expect("resumes lock");
        if let Some(entry) = resumes.get_mut(&attempt) {
            Self::rearm_entry(entry);
            drop(resumes);
            settlement.ensure_watchdog(&harness);
            return None;
        }
        let (steering, cancelled_batch, cancel, owned) = {
            let mut running = harness
                .inner
                .settlement
                .running
                .lock()
                .expect("running lock");
            match running
                .get_mut(&key)
                .filter(|entry| entry.active.turn_id == turn_id)
            {
                Some(turn) if turn.recovery != Recovery::Idle => return None,
                Some(turn) => {
                    turn.sealed = true;
                    turn.recovery = Recovery::Working;
                    (
                        turn.steering.clone(),
                        turn.cancelled_batch.take(),
                        turn.active.cancel.clone(),
                        true,
                    )
                }
                None => (None, None, pet_kernel::CancelToken::new(), false),
            }
        };
        let plan = Resume {
            inner: Arc::downgrade(&harness.inner),
            context: WorkerContext {
                identity,
                turn_id: turn_id.clone(),
                key: key.clone(),
                cause,
                goal_attempt,
                detail,
                steering,
                cancelled_batch,
                cancel,
                owned,
            },
        };
        #[cfg(test)]
        let execution = Arc::new(WorkerExecution::default());
        let worker = plan.arm(
            #[cfg(test)]
            execution.clone(),
        )?;
        let abort = worker.abort_handle();
        resumes.insert(
            attempt,
            ResumeEntry {
                plan,
                worker,
                #[cfg(test)]
                execution,
            },
        );
        drop(resumes);
        settlement.ensure_watchdog(&harness);
        Some(abort)
    }

    /// One settlement attempt loop. Every input it uses was decided before the first attempt
    /// (the token's reason and time, the sealed batch, the cause), so a retry hands the same
    /// facts over rather than inventing new ones.
    async fn run_worker(harness: Harness, context: WorkerContext) {
        let WorkerContext {
            identity,
            turn_id,
            key,
            cause,
            goal_attempt,
            detail,
            steering,
            cancelled_batch,
            cancel,
            owned,
        } = context;
        let display = crate::FanoutDisplay {
            harness: harness.clone(),
            goal_attempt,
        };
        let mut attempt = 0u32;
        let mut diagnosed = false;
        let mut failure_recorded = cause != pet_loop::recovery::SettlementCause::StoreBusy
            || !matches!(
                cancel.reason().as_deref(),
                Some("user_stop" | "user_cancel")
            );
        loop {
            attempt += 1;
            let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                if !failure_recorded {
                    // Keep the original transport error available even if a later attempt
                    // publishes a different final outcome or the ACP gateway restarts.
                    failure_recorded = harness
                        .store()
                        .record_turn_settlement_failure(&identity, &detail)
                        .is_ok();
                }
                pet_loop::recovery::settle_live_attempt(pet_loop::recovery::LiveAttempt {
                    store: harness.store(),
                    identity: &identity,
                    turn_id: &turn_id,
                    cause,
                    display: &display,
                    steering: steering
                        .as_deref()
                        .map(|queue| queue as &dyn pet_loop::SteeringQueue),
                    cancelled_batch: cancelled_batch.as_deref(),
                    cancel: cancel.request(),
                    owns_attempt: owned,
                })
                .and_then(|result| {
                    if result.is_some() {
                        // publish_through does not return previously published rows. A
                        // fanout panic may have prevented the claim callback for one.
                        let terminal = harness.store().read_turn_terminal(
                            &identity.session_id,
                            &identity.branch_id,
                            Some(&turn_id),
                        )?;
                        if let Some(event) = terminal {
                            let settlement = &harness.inner.settlement;
                            let needs_callback =
                                settlement.branch(&key).current().is_some_and(|turn| {
                                    turn.active() && turn.active.turn_id == turn_id
                                });
                            if needs_callback {
                                harness.observe_claim_event(&event, goal_attempt);
                            }
                        }
                    }
                    Ok(result)
                })
            }))
            .unwrap_or_else(|_| {
                Err(pet_loop::LoopError::Internal(
                    "settlement display panicked".into(),
                ))
            });
            match result {
                Ok(result) => {
                    let settlement = harness.inner.settlement.clone();
                    let mut running = settlement.running.lock().expect("running lock");
                    if let Some(turn) = running
                        .get_mut(&key)
                        .filter(|turn| turn.active.turn_id == turn_id)
                    {
                        turn.recovery = Recovery::Idle;
                        if result.is_none() {
                            turn.active.ended.store(true, Ordering::SeqCst);
                        } else {
                            settlement.refresh_journal(harness.store(), turn);
                            // A recovery worker is the one writer that runs **after** the
                            // runner has ended, which is what lets it retire a hold the
                            // runner could not (B1). A live turn keeps its hold: at its own
                            // publish time the runner is still alive (D4.5-A6).
                            Self::retire_unattributed_after_recovery(
                                turn,
                                harness.inner.tasks.as_ref(),
                            );
                        }
                        if turn.takeable() {
                            running.remove(&key);
                        }
                    }
                    drop(running);
                    if result == Some(true)
                        && cause == pet_loop::recovery::SettlementCause::StoreBusy
                    {
                        let _ = harness.store().audit(
                            "turn_settled_late",
                            json!({
                                "turnId": turn_id, "attempts": attempt, "originalFailure": detail,
                            }),
                        );
                    }
                    settlement
                        .resumes
                        .lock()
                        .expect("resumes lock")
                        .remove(&(key, turn_id));
                    return;
                }
                Err(error) => {
                    if !diagnosed
                        && !matches!(&error, pet_loop::LoopError::Store(store_error) if store_error.is_lock_conflict())
                    {
                        diagnosed = true;
                        eprintln!(
                            "pet-harness: settlement for {turn_id} quarantined: {error}; original failure: {detail}"
                        );
                        let _ = harness.store().audit("turn_settlement_refused", json!({
                        "turnId": turn_id, "attempts": attempt, "detail": error.to_string(), "originalFailure": detail,
                    }));
                    }
                    let set_phase = |phase| {
                        let mut claims = harness.inner.settlement.branch(&key);
                        if let Some(turn) = claims
                            .claims
                            .get_mut(&key)
                            .filter(|turn| turn.active.turn_id == turn_id)
                        {
                            turn.recovery = phase;
                        }
                    };
                    set_phase(Recovery::Quarantined);
                    tokio::time::sleep(std::time::Duration::from_millis(
                        LATE_SETTLEMENT_BACKOFF_MS.saturating_mul(u64::from(attempt.min(6))),
                    ))
                    .await;
                    set_phase(Recovery::Working);
                }
            }
        }
    }

    /// Retires an unattributed hold once a recovery worker has nothing left to hold for.
    ///
    /// The worker runs **after** the runner ended (that is what a recovery is), so, unlike a
    /// live turn publishing its own terminal, it can speak for the runner. What it still may
    /// not speak for: an open operation (`outcome_unknown`), a tool result that said it was
    /// not stopped (`unproven`), an unreadable journal, or a child task that might still be
    /// writing. With none of those, the terminal's "not quiescent" is a statement about a
    /// fact outside this process (an unconfirmed provider stream, an owner that died), and
    /// keeping the branch for it is a hold no client could ever release (B1). The durable
    /// record keeps its conservative `false`; only the lease is released.
    fn retire_unattributed_after_recovery(
        turn: &mut RunningTurn,
        tasks: &crate::tasks::TaskService,
    ) {
        if !turn.unattributed || turn.journal_unreadable {
            return;
        }
        if !turn.unproven.is_empty() || !turn.outcome_unknown.is_empty() {
            return;
        }
        if tasks.has_parent(&turn.active.turn_id) {
            // A child of this turn may still be writing and its drain is not observed here:
            // a real un-quiescent writer is not released.
            return;
        }
        turn.unattributed = false;
    }

    /// Re-arms each owed attempt only after its previous task has fully finished.
    fn rearm_entry(entry: &mut ResumeEntry) -> bool {
        if !entry.worker.is_finished() {
            return true;
        }
        let Some(worker) = entry.plan.arm(
            #[cfg(test)]
            entry.execution.clone(),
        ) else {
            return false;
        };
        entry.worker = worker;
        true
    }

    pub(crate) fn rearm_finished(&self) {
        if tokio::runtime::Handle::try_current().is_err() {
            return;
        }
        // A registered plan remains owed even if a later attempt now owns its branch.
        // Replace only completed tasks, under the same lock that registers new tasks.
        let inner = {
            let mut resumes = self.resumes.lock().expect("resumes lock");
            resumes.retain(|_, entry| Self::rearm_entry(entry));
            resumes
                .values()
                .next()
                .and_then(|entry| entry.plan.inner.upgrade())
        };
        if let Some(inner) = inner {
            self.ensure_watchdog(&Harness { inner });
        }
    }

    fn ensure_watchdog(&self, harness: &Harness) {
        let mut slot = self.watchdog.lock().expect("watchdog lock");
        if slot
            .as_ref()
            .is_some_and(|watchdog| !watchdog.is_finished())
        {
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            return;
        };
        let settlement = self.clone();
        let inner = Arc::downgrade(&harness.inner);
        *slot = Some(handle.spawn(async move {
            loop {
                tokio::time::sleep(std::time::Duration::from_millis(200)).await;
                if inner.upgrade().is_none() {
                    // The harness is gone: this process no longer owes anything in memory.
                    return;
                }
                settlement.rearm_finished();
            }
        }));
    }

    /// Removes the watchdog, which is how a test produces the situation it exists for: a
    /// process whose only re-arming supervisor is gone while a claim still owes a settlement.
    #[cfg(test)]
    pub(crate) fn abort_watchdog(&self) {
        if let Ok(slot) = self.watchdog.lock() {
            if let Some(handle) = slot.as_ref() {
                handle.abort();
            }
        }
    }

    /// Whether that task has actually ended. `abort` is a request, so a test that needs the
    /// watchdog *gone* has to observe the end rather than assume it.
    #[cfg(test)]
    pub(crate) fn watchdog_finished(&self) -> bool {
        self.watchdog
            .lock()
            .map(|slot| slot.as_ref().is_none_or(|handle| handle.is_finished()))
            .unwrap_or(true)
    }

    /// Number of attempt-scoped recovery entries still owed.
    #[cfg(test)]
    pub(crate) fn workers(&self) -> usize {
        self.resumes
            .lock()
            .map(|resumes| resumes.len())
            .unwrap_or(0)
    }

    #[cfg(test)]
    fn execution_for(&self, attempt: &(String, String)) -> Arc<WorkerExecution> {
        self.resumes
            .lock()
            .unwrap()
            .get(attempt)
            .unwrap()
            .execution
            .clone()
    }

    /// Whether `turn_id` still owns the claim for `key` (used to keep a finished
    /// turn from writing over a newer turn's shared per-session state).
    pub(crate) fn with_owner(&self, key: &str, turn_id: &str, apply: impl FnOnce()) {
        let running = self.running.lock().expect("running lock");
        if running
            .get(key)
            .is_some_and(|turn| turn.active.turn_id == turn_id)
        {
            apply();
        }
    }

    pub(crate) fn release_claim_after_manual_reconcile(
        &self,
        store: &Store,
        identity: &Identity,
        operation: &str,
    ) -> bool {
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = self.running.lock().expect("running lock");
        let Some(turn) = running
            .get_mut(&key)
            .filter(|turn| identity.turn_id.as_ref() == Some(&turn.active.turn_id))
        else {
            return false;
        };
        let held = !turn.takeable();
        if turn.unproven.remove(operation) {
            turn.stopped.insert(operation.into());
        }
        self.refresh_journal(store, turn);
        held && turn.takeable()
    }

    fn refresh_journal(&self, store: &Store, turn: &mut RunningTurn) {
        use pet_kernel::event::OperationState;
        match store.operations_for_turn(&turn.active.turn_id) {
            Ok(rows) => {
                turn.outcome_unknown = rows
                    .into_iter()
                    .filter(|row| {
                        matches!(row.state, OperationState::Started | OperationState::Unknown)
                    })
                    .map(|row| row.operation_id)
                    .collect();
                turn.journal_unreadable = false;
            }
            Err(_) => {
                self.journal.get_or_init(|| store.clone());
                turn.journal_unreadable = true;
            }
        }
    }

    /// What a **normal** parent end does with its children (F3B Task C1).
    ///
    /// The service decides, from what the spawn recorded: a turn that detached a child lets it
    /// continue in the background — a running one keeps its slot, a queued one stays in the queue
    /// and is admitted when a slot frees — while every other turn keeps `CancelRemaining`. This is
    /// deliberately not the same function as [`Harness::close_child_tasks`]: a stop must stop
    /// everything, including detached work and its queue, while a delivery must not.
    ///
    /// One owner now calls it: [`OrdinaryTurnLifetime`], which consumes it on the normal path and
    /// reaches it from `Drop` on every other exit. It used to be called from the terminal sink as
    /// well, except for the turn that durably asked for a goal review — its review is a child of
    /// that turn and needs the dispatch this call closes — and that second call site was the
    /// split this guard removes. One implementation, one call moment.
    pub(crate) fn settle_child_tasks(
        tasks: &Arc<crate::tasks::TaskService>,
        turn_id: &str,
    ) -> SweepSchedule {
        if !tasks.has_parent(turn_id) {
            return SweepSchedule::NothingToSweep;
        }
        let tasks = Arc::clone(tasks);
        let turn_id = turn_id.to_string();
        let Ok(handle) = sweep_target() else {
            return SweepSchedule::NoRuntime;
        };
        handle.spawn(async move {
            let _ = tasks.finish_after_terminal(&turn_id).await;
        });
        SweepSchedule::Scheduled
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::Identity;

    fn fixture(label: &str) -> (Harness, Identity, String) {
        let root = std::env::temp_dir().join(format!(
            "pet-review-registry-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let harness = Harness::open(crate::HarnessConfig::new(root.join("store"), &root)).unwrap();
        let identity = harness.instance_identity();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        (harness, identity, key)
    }

    fn unreadable_journal(label: &str) -> (Harness, Identity, rusqlite::Connection) {
        let (harness, identity, key) = fixture(label);
        let previous = identity.clone().with_turn("turn:previous");
        harness
            .inner
            .settlement
            .branch(&key)
            .install(RunningTurn::new(
                previous.turn_id.clone().unwrap(),
                pet_kernel::CancelToken::new(),
                None,
                None,
            ));
        let db = rusqlite::Connection::open(pet_store::schema::db_path(
            &harness.config().workspace.join("store"),
        ))
        .unwrap();
        db.execute_batch("ALTER TABLE operations RENAME TO hidden_operations")
            .unwrap();
        harness
            .inner
            .settlement
            .settle(harness.store(), &previous, Some(true), Some(false));
        assert!(
            harness
                .inner
                .settlement
                .branch(&key)
                .current()
                .unwrap()
                .journal_unreadable
        );

        (harness, identity, db)
    }

    #[tokio::test]
    async fn one_shot_admission_rechecks_an_unreadable_terminal_journal() {
        use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
        let (harness, identity, db) = unreadable_journal("one-shot-journal");
        db.execute_batch("ALTER TABLE hidden_operations RENAME TO operations")
            .unwrap();
        let harness = harness.with_provider(Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("next answer"),
        ]))));
        harness
            .run_once(
                identity.with_turn("turn:next"),
                "submission:next",
                &json!({"text":"next"}),
                pet_loop::TurnControl::headless(pet_kernel::CancelToken::new()),
            )
            .await
            .expect("the one-shot entry also releases a proven clean branch");
    }

    #[tokio::test]
    async fn admission_rechecks_an_unreadable_terminal_journal() {
        use pet_rpc::Backend;
        let (harness, identity, db) = unreadable_journal("journal-recheck");
        let submission = "submission:after-read-error";
        let payload = json!({"text": "next"});
        let accepted = harness
            .accept(&identity, submission, &payload, None)
            .unwrap();
        let start = || harness.start_turn(&identity, accepted.receipt(), submission, &payload);
        assert_eq!(
            start().unwrap_err().code,
            pet_rpc::RpcCode::ProtocolViolation
        );
        db.execute_batch("ALTER TABLE hidden_operations RENAME TO operations")
            .unwrap();
        assert!(start()
            .expect("a readable empty journal releases the branch")
            .is_some());
    }

    /// A sweep that cannot reach a runtime says so; it is never reported as scheduled.
    ///
    /// This is the fact the guard must not fake: `Drop` has no second chance to schedule the
    /// sweep, so "no runtime" has to survive as an answer rather than become a success.
    #[test]
    fn a_sweep_without_a_runtime_is_not_a_scheduled_sweep() {
        assert_eq!(sweep_target().err(), Some(SweepSchedule::NoRuntime));
    }

    #[tokio::test]
    async fn a_turn_that_never_created_a_pool_has_nothing_to_sweep() {
        let (harness, _identity, _key) = fixture("nothing-to-sweep");
        assert_eq!(
            Settlement::settle_child_tasks(&harness.tasks(), "turn:never-created"),
            SweepSchedule::NothingToSweep
        );
    }

    #[tokio::test]
    async fn a_live_pool_hands_the_sweep_to_the_runtime() {
        let (harness, identity, _key) = fixture("sweep-scheduled");
        let turn = format!("turn:sweep-{}", identity.session_id);
        harness
            .tasks()
            .begin_turn(&turn, harness.config().workspace.clone(), Some(4))
            .expect("the turn's pool");
        assert_eq!(
            Settlement::settle_child_tasks(&harness.tasks(), &turn),
            SweepSchedule::Scheduled
        );
        let _ = harness.tasks().end_turn(&turn);
    }

    /// A guard closes only the registration **it** installed.
    ///
    /// Two reviews for the same turn can overlap when the first one's future is still unwinding
    /// while a retry registers: the first guard's `Drop` must not delete the second entry. The
    /// instance is what tells them apart, and a stop after the stale guard is dropped still
    /// reaches the live registration.
    #[tokio::test]
    async fn a_stale_guard_does_not_delete_a_newer_registration_for_the_same_turn() {
        let (harness, identity, key) = fixture("stale-guard");
        let turn = "turn:registry";
        let first = pet_kernel::CancelToken::new();
        let guard = harness
            .inner
            .settlement
            .register_review(&key, turn, first.clone());
        let second = pet_kernel::CancelToken::new();
        let live = harness
            .inner
            .settlement
            .register_review(&key, turn, second.clone());

        drop(guard);
        assert!(
            !first.is_cancelled(),
            "dropping a guard is not a stop, and it must not signal that token either"
        );
        let stop = harness
            .inner
            .settlement
            .request_stop(&identity, Some(turn), "user_stop")
            .expect("the newer registration is still the stop entry");
        assert_eq!(stop.0, turn);
        assert!(
            second.is_cancelled(),
            "the stop reached the live registration, not the stale one"
        );
        assert!(
            !first.is_cancelled(),
            "the stale registration's token is not what the stop found"
        );
        drop(live);

        let refusal = harness
            .inner
            .settlement
            .request_stop(&identity, Some(turn), "user_stop")
            .expect_err("no review and no claim remain for this turn");
        assert_eq!(refusal.code, pet_rpc::RpcCode::NotAttached, "{refusal:?}");
    }

    /// Two turns' reviews coexist on one branch, and a stop naming each of them reaches only its
    /// own.
    ///
    /// One entry per branch was a single slot: a second review overwrote the first, and a stop
    /// naming the first turn then matched neither the registry nor the (sealed) claim. The map
    /// is keyed by turn now, so both are live and cancellable in either order.
    #[tokio::test]
    async fn overlapping_reviews_are_separately_cancellable() {
        let (harness, identity, key) = fixture("overlap");
        let a_token = pet_kernel::CancelToken::new();
        let b_token = pet_kernel::CancelToken::new();
        let a = harness
            .inner
            .settlement
            .register_review(&key, "turn:a", a_token.clone());
        let _b = harness
            .inner
            .settlement
            .register_review(&key, "turn:b", b_token.clone());

        let stopped = harness
            .inner
            .settlement
            .request_stop(&identity, Some("turn:a"), "user_stop")
            .expect("turn A's review is a stop entry of its own");
        assert_eq!(stopped.0, "turn:a");
        assert!(a_token.is_cancelled(), "A's review was cancelled");
        assert!(
            !b_token.is_cancelled(),
            "B's review is untouched by a stop naming A"
        );

        let stopped = harness
            .inner
            .settlement
            .request_stop(&identity, Some("turn:b"), "user_stop")
            .expect("B is still cancellable after A");
        assert_eq!(stopped.0, "turn:b");
        assert!(b_token.is_cancelled());
        drop(a);
    }

    /// A stop that names no turn is a stop of the branch: every review in flight goes with it.
    ///
    /// The registry holds one entry per turn, so two reviews can overlap on one branch while the
    /// claim is already gone. A stop that names no turn used to take the first entry only, which
    /// left the other review running after the user had stopped the branch.
    #[tokio::test]
    async fn an_unnamed_stop_cancels_every_review_on_the_branch() {
        let (harness, identity, key) = fixture("unnamed-overlap");
        let a_token = pet_kernel::CancelToken::new();
        let b_token = pet_kernel::CancelToken::new();
        let _a = harness
            .inner
            .settlement
            .register_review(&key, "turn:a", a_token.clone());
        let _b = harness
            .inner
            .settlement
            .register_review(&key, "turn:b", b_token.clone());

        let stopped = harness
            .inner
            .settlement
            .request_stop(&identity, None, "user_stop")
            .expect("both reviews are in flight and either is a stop entry");
        assert_eq!(stopped.0, "turn:a", "the ack names the first turn");
        assert!(stopped.1, "this request is the first to cancel A");
        assert!(a_token.is_cancelled(), "A's review was cancelled");
        assert!(
            b_token.is_cancelled(),
            "a stop that names no turn stops the whole branch, not only the first turn"
        );
    }

    /// A review registered after a stop is a new turn's work and is left alone.
    ///
    /// The stop cancels the reviews that exist when it runs; it is not a standing state that
    /// reaches whatever registers next.
    #[tokio::test]
    async fn a_review_registered_after_a_stop_is_not_cancelled_by_it() {
        let (harness, identity, key) = fixture("stop-then-new");
        let a_token = pet_kernel::CancelToken::new();
        let a = harness
            .inner
            .settlement
            .register_review(&key, "turn:a", a_token.clone());
        let stopped = harness
            .inner
            .settlement
            .request_stop(&identity, None, "user_stop")
            .expect("A's review is a stop entry");
        assert_eq!(stopped.0, "turn:a");
        assert!(a_token.is_cancelled());
        drop(a);

        let b_token = pet_kernel::CancelToken::new();
        let _b = harness
            .inner
            .settlement
            .register_review(&key, "turn:b", b_token.clone());
        assert!(
            !b_token.is_cancelled(),
            "the stop already landed: a review registered afterwards is a new turn's work"
        );
    }

    /// With the claim still live, an unnamed stop reaches it **and** the older review.
    ///
    /// `close_child_tasks` needs the live turn's id, so the claim is what the ack names; the
    /// review from the previous turn is the rest of the branch's in-flight work.
    #[tokio::test]
    async fn an_unnamed_stop_reaches_the_live_claim_and_the_older_review() {
        let (harness, identity, key) = fixture("claim-and-review");
        let older_token = pet_kernel::CancelToken::new();
        let _older = harness
            .inner
            .settlement
            .register_review(&key, "turn:a", older_token.clone());
        let claim_token = pet_kernel::CancelToken::new();
        harness
            .inner
            .settlement
            .branch(&key)
            .install(RunningTurn::new(
                "turn:b".into(),
                claim_token.clone(),
                None,
                None,
            ));

        let stopped = harness
            .inner
            .settlement
            .request_stop(&identity, None, "user_stop")
            .expect("the live claim takes a stop");
        assert_eq!(stopped.0, "turn:b", "the ack names the live claim");
        assert!(stopped.1, "the claim is the first to be stopped");
        assert!(claim_token.is_cancelled(), "the live turn was stopped");
        assert!(
            older_token.is_cancelled(),
            "the previous turn's review is the branch's other in-flight work"
        );
    }

    /// `close` answers whether a stop had landed by the moment it closed, and it closes under
    /// the same lock a stop takes.
    #[tokio::test]
    async fn closing_a_registration_reports_the_stop_that_beat_it() {
        let (harness, _identity, key) = fixture("close-order");
        let token = pet_kernel::CancelToken::new();
        let guard = harness
            .inner
            .settlement
            .register_review(&key, "turn:closed", token.clone());
        assert!(
            !guard.close(),
            "a review nobody stopped closes as not cancelled"
        );
        // Idempotent: a second close answers the same fact and removes nothing else.
        assert!(!guard.close());

        let token = pet_kernel::CancelToken::new();
        let guard = harness
            .inner
            .settlement
            .register_review(&key, "turn:stopped", token.clone());
        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        assert!(
            guard.close(),
            "a stop that landed first is visible at the decision point"
        );
    }

    #[tokio::test]
    async fn aborted_quarantined_worker_hands_off_an_accepted_stop() {
        let root = std::env::temp_dir().join(format!("pet-worker-handoff-{}", std::process::id()));
        let harness = Harness::open(crate::HarnessConfig::new(root.join("store"), &root)).unwrap();
        let identity = harness.instance_identity().with_turn("turn:worker-handoff");
        let turn = identity.turn_id.as_deref().unwrap();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        harness
            .store()
            .record_turn_start(&identity, turn, None)
            .unwrap();
        let token = pet_kernel::CancelToken::new();
        token.cancel("owner_destroy", "2026-01-01T00:00:00.456Z");
        harness
            .inner
            .settlement
            .branch(&key)
            .install(RunningTurn::new(turn.into(), token, None, None));
        let sql =
            rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store"))).unwrap();
        sql.execute_batch("CREATE TRIGGER worker_fault BEFORE INSERT ON events WHEN NEW.category='turn_terminal' BEGIN SELECT RAISE(ABORT, 'worker handoff fault'); END;").unwrap();
        let worker = Settlement::spawn_recovery(
            harness.clone(),
            &identity,
            pet_loop::recovery::SettlementCause::RunnerPanicked,
            false,
            "fixture".into(),
        );
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            while !harness
                .inner
                .settlement
                .branch(&key)
                .current()
                .is_some_and(|t| t.recovery == Recovery::Quarantined)
            {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        worker.unwrap().abort();
        sql.execute_batch("DROP TRIGGER worker_fault;").unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            loop {
                if harness
                    .store()
                    .turn(turn)
                    .unwrap()
                    .unwrap()
                    .terminal_event_id
                    .is_some()
                {
                    break;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("another worker must complete the same attempt");
        let resolution = harness
            .store()
            .durable_cancel_resolution(&identity, turn)
            .unwrap()
            .unwrap();
        assert_eq!(resolution.payload["cancelReason"], "owner_destroy");
        assert_eq!(
            resolution.payload["requestedAt"],
            "2026-01-01T00:00:00.456Z"
        );
        let events = harness
            .store()
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap();
        assert_eq!(
            events
                .iter()
                .filter(|e| e.category == pet_kernel::event::Category::TurnTerminal)
                .count(),
            1
        );
        drop(sql);
        drop(harness);
        remove_store_root(&root);
    }

    /// One accepted stop whose terminal write was refused, so the process owes the settlement:
    /// the turn ran a real tool, was cancelled while its second model round was in flight, and
    /// sealed a real `cancelled_batch` before the append failed.
    struct OwedStop {
        root: std::path::PathBuf,
        harness: Harness,
        identity: Identity,
        turn: String,
        /// When the RPC accepted the stop: the `requestedAt` the resolution has to carry.
        requested_after: String,
        requested_before: String,
        provider: Arc<pet_providers::ScriptedProvider>,
        sql: rusqlite::Connection,
        key: String,
    }

    async fn an_accepted_stop_with_a_refused_append(label: &str, reason: &str) -> OwedStop {
        use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

        let root = std::env::temp_dir().join(format!(
            "pet-worker-takeover-{label}-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).unwrap();
        let target = workspace.join("changed.txt");
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&target),
                    "content": "changed",
                }),
                delay_ms: None,
            }]),
            {
                let mut slow = ScriptedTurn::text("a second round the stop interrupts");
                slow.delay_ms = Some(60_000);
                slow
            },
        ])));
        let harness = Harness::open(crate::HarnessConfig::new(root.join("store"), &workspace))
            .unwrap()
            .with_workflow(crate::ApprovalPolicy::Allow)
            .with_provider(provider.clone());
        let identity = harness
            .instance_identity()
            .with_turn(&format!("turn:worker-takeover-{label}"));
        let turn = identity.turn_id.clone().unwrap();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let sql =
            rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store"))).unwrap();
        sql.execute_batch(
            "CREATE TRIGGER takeover_fault BEFORE INSERT ON events \
             WHEN NEW.category = 'turn_terminal' \
             BEGIN SELECT RAISE(ABORT, 'fixture terminal fault'); END;",
        )
        .unwrap();
        let cancel = pet_kernel::CancelToken::new();
        let run = tokio::spawn({
            let harness = harness.clone();
            let identity = identity.clone();
            let cancel = cancel.clone();
            async move {
                let payload = json!({"text":"write it, then say so"});
                harness
                    .run_once(
                        identity,
                        "submission:worker-takeover",
                        &payload,
                        pet_loop::TurnControl {
                            cancel,
                            display: Arc::new(pet_loop::NullDisplay),
                            // The fixture's tool must really run: a refused approval would
                            // leave nothing to prove was committed once.
                            approvals: Arc::new(pet_loop::ScriptedBroker::new(
                                pet_loop::ApprovalDecision::Allow,
                            )),
                            steering: Arc::new(pet_loop::SharedSteering::new()),
                        },
                    )
                    .await
            }
        });
        tokio::time::timeout(std::time::Duration::from_secs(20), async {
            while provider.call_count() < 2 {
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
            }
        })
        .await
        .expect("the second round is in flight");
        let requested_before = pet_kernel::time::now_rfc3339_millis();
        pet_rpc::Backend::cancel(&harness, &identity, Some(&turn), reason).unwrap();
        let requested_after = pet_kernel::time::now_rfc3339_millis();
        let outcome = tokio::time::timeout(std::time::Duration::from_secs(20), run)
            .await
            .expect("the refused append ends the run")
            .unwrap();
        assert!(
            outcome.is_err(),
            "the fixture must refuse the runner's own terminal append"
        );
        OwedStop {
            root,
            harness,
            identity,
            turn,
            requested_after,
            requested_before,
            provider,
            sql,
            key,
        }
    }

    impl OwedStop {
        /// A finished handle or an installed successor proves the predecessor has exited.
        async fn wait_worker_over(&self, worker: tokio::task::Id) {
            tokio::time::timeout(std::time::Duration::from_secs(10), async {
                loop {
                    let over = self
                        .harness
                        .inner
                        .settlement
                        .resumes
                        .lock()
                        .map(|resumes| {
                            resumes
                                .get(&(self.key.clone(), self.turn.clone()))
                                .is_none_or(|entry| {
                                    entry.worker.id() != worker || entry.worker.is_finished()
                                })
                        })
                        .unwrap_or(true);
                    if over {
                        break;
                    }
                    tokio::task::yield_now().await;
                }
            })
            .await
            .expect("the aborted worker must be over");
        }

        /// The id of the worker the refused append armed.
        fn worker_id(&self) -> tokio::task::Id {
            self.harness
                .inner
                .settlement
                .resumes
                .lock()
                .expect("resumes lock")
                .get(&(self.key.clone(), self.turn.clone()))
                .map(|entry| entry.worker.id())
                .expect("an accepted stop owes a settlement worker")
        }

        /// The worker the refused append armed, as an abort handle — the test's only way to
        /// produce "this worker is gone" without a second writer.
        fn worker(&self) -> tokio::task::AbortHandle {
            self.harness
                .inner
                .settlement
                .resumes
                .lock()
                .expect("resumes lock")
                .get(&(self.key.clone(), self.turn.clone()))
                .map(|entry| entry.worker.abort_handle())
                .expect("an accepted stop owes a settlement worker")
        }

        async fn settled_terminal(&self) -> pet_kernel::event::EventEnvelope {
            tokio::time::timeout(std::time::Duration::from_secs(20), async {
                loop {
                    let terminal = self
                        .harness
                        .store()
                        .durable_turn_terminal(
                            &self.identity.session_id,
                            &self.identity.branch_id,
                            &self.turn,
                        )
                        .unwrap();
                    if let Some(terminal) = terminal {
                        if self
                            .harness
                            .store()
                            .turn(&self.turn)
                            .unwrap()
                            .and_then(|row| row.terminal_event_id)
                            .is_some()
                        {
                            break terminal;
                        }
                    }
                    tokio::time::sleep(std::time::Duration::from_millis(20)).await;
                }
            })
            .await
            .expect("the takeover must settle the owed attempt")
        }

        /// The invariants every hand-off owes, whoever did the handing over.
        fn assert_one_terminal_and_one_resolution(&self, aborted_at: &str) {
            let store = self.harness.store();
            let events = store
                .read_all_events(&self.identity.session_id, &self.identity.branch_id)
                .unwrap();
            let of = |category| {
                events
                    .iter()
                    .filter(move |event| event.category == category)
                    .collect::<Vec<_>>()
            };
            let terminals = of(pet_kernel::event::Category::TurnTerminal);
            assert_eq!(terminals.len(), 1, "one attempt, one terminal");
            assert_eq!(terminals[0].payload["terminalState"], "cancelled");
            assert_eq!(
                terminals[0].payload["reasonCodes"][0]["code"], "owner_destroyed",
                "the accepted stop's first cause, not the successor's"
            );
            assert_eq!(terminals[0].payload["finalizationAttempts"], 0);
            let resolutions = of(pet_kernel::event::Category::CancelResolution);
            assert_eq!(resolutions.len(), 1, "one attempt, one resolution");
            let resolution = &resolutions[0].payload;
            assert_eq!(resolution["cancelReason"], "owner_destroy");
            let requested_at = resolution["requestedAt"].as_str().unwrap();
            assert!(
                self.requested_before.as_str() <= requested_at
                    && requested_at <= self.requested_after.as_str(),
                "the request time is the accepted stop's ({requested_at}), not a later reading: \
                 [{}, {}]",
                self.requested_before,
                self.requested_after
            );
            // `ackAt` is written at the seal, before the failing append. A successor that
            // rebuilt the record would stamp a newer one; this proves the batch was carried.
            let ack_at = resolution["ackAt"].as_str().unwrap();
            assert!(
                ack_at <= aborted_at,
                "the resolution is the sealed batch ({ack_at}), not a record rebuilt after the \
                 hand-off ({aborted_at})"
            );
            assert_eq!(of(pet_kernel::event::Category::Delivery).len(), 0);
            assert_eq!(of(pet_kernel::event::Category::ToolCall).len(), 1);
            assert_eq!(of(pet_kernel::event::Category::ToolResult).len(), 1);
            assert_eq!(
                std::fs::read_to_string(self.harness.config().workspace.join("changed.txt"))
                    .unwrap(),
                "changed",
                "the tool's effect exists once"
            );
        }
    }

    /// Windows refuses to remove a directory while any handle under it is open, and a worker
    /// that has just published its terminal may still be finishing its own bookkeeping. That
    /// is a test-cleanup fact, not a product one: wait for the process's own threads to be
    /// done rather than pretending the directory is removable at that instant.
    fn remove_store_root(root: &std::path::Path) {
        for _ in 0..250 {
            if std::fs::remove_dir_all(root).is_ok() || !root.exists() {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        std::fs::remove_dir_all(root).expect("the test's own store must be removable");
    }

    /// The first worker enters and is aborted, and the process still hands the **sealed
    /// batch** to a successor: one terminal, one resolution, the accepted reason and its own
    /// request time, no second tool run and no delivery.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn aborting_a_fresh_worker_hands_the_sealed_batch_to_a_successor() {
        let owed = an_accepted_stop_with_a_refused_append("fresh", "owner_destroy").await;
        let settlement = &owed.harness.inner.settlement;
        let execution = settlement.execution_for(&(owed.key.clone(), owed.turn.clone()));
        async fn wait_count(
            execution: &WorkerExecution,
            counter: &std::sync::atomic::AtomicUsize,
            count: usize,
        ) {
            tokio::time::timeout(std::time::Duration::from_secs(10), async {
                while counter.load(Ordering::SeqCst) < count {
                    execution.changed.notified().await;
                }
            })
            .await
            .expect("worker execution boundary");
        }
        wait_count(&execution, &execution.started, 1).await;
        let worker_id = owed.worker_id();
        let aborted_at = pet_kernel::time::now_rfc3339_millis();
        owed.worker().abort();
        owed.wait_worker_over(worker_id).await;
        assert_eq!(execution.exited.load(Ordering::SeqCst), 1);
        let calls = owed.provider.call_count();
        wait_count(&execution, &execution.started, 2).await;
        owed.sql
            .execute_batch("DROP TRIGGER takeover_fault;")
            .unwrap();
        let terminal = owed.settled_terminal().await;
        assert!(terminal.watermark.published_at.is_some());
        wait_count(&execution, &execution.exited, 2).await;
        assert_eq!(execution.started.load(Ordering::SeqCst), 2);
        assert_eq!(execution.maximum.load(Ordering::SeqCst), 1);
        assert_eq!(execution.active.load(Ordering::SeqCst), 0);
        assert_eq!(settlement.workers(), 0);
        owed.assert_one_terminal_and_one_resolution(&aborted_at);
        assert_eq!(
            owed.provider.call_count(),
            calls,
            "no model request after the stop"
        );
        let root = owed.root.clone();
        drop(owed);
        remove_store_root(&root);
    }

    /// A runtime may disappear between a read and the spawned takeover poll. The owed entry stays
    /// registered, and a read in a later runtime must re-arm it and restore watchdog supervision.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn a_lost_watchdog_is_taken_over_by_the_next_read_of_the_branch() {
        let owed = an_accepted_stop_with_a_refused_append("watchdog", "owner_destroy").await;
        let worker_id = owed.worker_id();
        let settlement = owed.harness.inner.settlement.clone();
        settlement.abort_watchdog();
        tokio::time::timeout(std::time::Duration::from_secs(10), async {
            while !settlement.watchdog_finished() {
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
            }
        })
        .await
        .expect("the watchdog must really be gone");
        let aborted_at = pet_kernel::time::now_rfc3339_millis();
        owed.worker().abort();
        owed.wait_worker_over(worker_id).await;
        assert!(
            owed.harness
                .store()
                .durable_turn_terminal(
                    &owed.identity.session_id,
                    &owed.identity.branch_id,
                    &owed.turn
                )
                .unwrap()
                .is_none(),
            "no supervisor is left to re-arm, so the claim must still be owed"
        );

        let same_harness = owed.harness.clone();
        let identity = owed.identity.clone();
        let running = std::thread::spawn(move || {
            let brief = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            brief.block_on(async {
                pet_rpc::Backend::running_turn(
                    &same_harness,
                    &identity.session_id,
                    &identity.branch_id,
                )
            })
        })
        .join()
        .unwrap();
        assert_eq!(
            running.as_deref(),
            Some(owed.turn.as_str()),
            "the read sees the unsettled attempt"
        );
        assert!(settlement.watchdog_finished());
        owed.sql
            .execute_batch("DROP TRIGGER takeover_fault;")
            .unwrap();
        pet_rpc::Backend::running_turn(
            &owed.harness,
            &owed.identity.session_id,
            &owed.identity.branch_id,
        );
        assert!(
            !settlement.watchdog_finished(),
            "the surviving runtime owns a replacement watchdog"
        );
        let terminal = owed.settled_terminal().await;
        assert!(terminal.watermark.published_at.is_some());
        owed.assert_one_terminal_and_one_resolution(&aborted_at);
        assert!(pet_rpc::Backend::running_turn(
            &owed.harness,
            &owed.identity.session_id,
            &owed.identity.branch_id
        )
        .is_none());
        let root = owed.root.clone();
        drop(owed);
        remove_store_root(&root);
    }

    /// A4: a late `user_stop` settlement must leave the branch **usable**, not merely
    /// mark its own claim takeable.
    ///
    /// The claim is an in-process lease, and a release that only the lease notices is not
    /// the fact a client can act on: the next submission goes through the backend's own
    /// admission and start path, which is what this asserts. The turn is a real one — the
    /// runner's terminal append was refused, the stop was accepted, and the settlement
    /// worker finished it.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn a_late_user_stop_lets_the_same_branch_start_another_turn() {
        use pet_kernel::AcceptOutcome;
        let owed = an_accepted_stop_with_a_refused_append("late-user-stop", "user_stop").await;
        owed.sql
            .execute_batch("DROP TRIGGER takeover_fault;")
            .unwrap();
        let terminal = owed.settled_terminal().await;
        assert_eq!(terminal.payload["terminalState"], "cancelled");
        assert_eq!(
            terminal.payload["quiescence"]["executionQuiescent"], true,
            "{}",
            terminal.payload
        );
        assert_eq!(
            terminal.payload["quiescence"]["sideEffectUnknown"], false,
            "{}",
            terminal.payload
        );
        let resolution = owed
            .harness
            .store()
            .durable_cancel_resolution(&owed.identity, &owed.turn)
            .unwrap()
            .unwrap();
        assert_eq!(resolution.payload["quiescenceAttested"], true);
        assert_eq!(resolution.payload["executionQuiescent"], true);

        let submission = "submission:after-late-stop";
        let payload = json!({"text": "the next turn"});
        let accepted =
            pet_rpc::Backend::accept(&owed.harness, &owed.identity, submission, &payload, None)
                .expect("the branch accepts a new submission");
        assert!(matches!(&accepted, AcceptOutcome::New(_)), "{accepted:?}");
        let next = pet_rpc::Backend::start_turn(
            &owed.harness,
            &owed.identity,
            accepted.receipt(),
            submission,
            &payload,
        )
        .expect("the branch takes a new turn")
        .expect("a new turn id");
        assert_ne!(next, owed.turn, "a new turn, not the settled one");

        // Stop it before the fixture's next model round, then wait for its terminal:
        // a task that outlived the test would keep the store handle open.
        pet_rpc::Backend::cancel(&owed.harness, &owed.identity, Some(&next), "user_stop")
            .expect("the new turn takes a stop");
        tokio::time::timeout(std::time::Duration::from_secs(20), async {
            loop {
                if owed
                    .harness
                    .store()
                    .turn(&next)
                    .unwrap()
                    .and_then(|row| row.terminal_state)
                    .is_some()
                {
                    break;
                }
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("the new turn reaches a terminal");

        let root = owed.root.clone();
        drop(owed);
        remove_store_root(&root);
    }
}

#[cfg(test)]
mod stop_tests {
    use super::*;
    use pet_kernel::{event::TerminalState, CancelToken};

    #[tokio::test]
    async fn turn_cancel_cascades_after_acp_set_the_token_before_install() {
        use crate::tasks::{ParentScope, ResultKind, SpawnRequest, TaskBudget, WorkspaceMode};
        use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
        use std::time::Duration;

        let root = std::env::temp_dir().join(format!("pet-acp-child-{}", std::process::id()));
        std::fs::create_dir_all(root.join("workspace")).unwrap();
        let mut slow = ScriptedTurn::text("child answer");
        slow.delay_ms = Some(60_000);
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![slow])));
        let harness = Harness::open(crate::HarnessConfig::new(
            root.join("store"),
            root.join("workspace"),
        ))
        .unwrap()
        .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:acp-child");
        let turn = identity.turn_id.as_deref().unwrap();
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let settlement = &harness.inner.settlement;
        let token = CancelToken::new();
        assert_eq!(
            settlement.request_prompt_stop(harness.store(), &identity, &token),
            None
        );
        let accepted = token.request().unwrap().clone();
        harness
            .store()
            .record_turn_start(&identity, turn, None)
            .unwrap();
        settlement
            .branch(&key)
            .install(RunningTurn::new(turn.into(), token.clone(), None, None));
        let scope = ParentScope::turn(turn, &identity.session_id, root.join("workspace"), 16);
        let child = harness
            .tasks()
            .spawn(
                &scope,
                SpawnRequest {
                    task: "read the workspace".into(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(2),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .unwrap();
        tokio::time::timeout(Duration::from_secs(10), provider.wait_for_call())
            .await
            .unwrap();
        pet_rpc::Backend::cancel(&harness, &identity, Some(turn), "owner_destroy").unwrap();
        pet_rpc::Backend::cancel(&harness, &identity, Some(turn), "user_stop").unwrap();
        let result = tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                if let Some(result) = harness
                    .tasks()
                    .child(&child.task_id)
                    .and_then(|state| state.result)
                {
                    break result;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert_eq!(result.kind, ResultKind::Cancelled);
        assert_eq!(token.request(), Some(&accepted));
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn pre_install_prompt_stop_claims_child_cascade_once_and_seal_refuses_late_stop() {
        let root = std::env::temp_dir().join(format!("pet-acp-claim-{}", std::process::id()));
        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:test",
            1,
        ))
        .unwrap();
        let scope = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            "session:test",
            "branch:main",
        );
        let first = scope.with_turn("turn:first");
        let first_token = CancelToken::new();
        let settlement = Settlement::default();
        let key = format!("{}:{}", scope.session_id, scope.branch_id);
        assert_eq!(
            settlement.request_prompt_stop(&store, &first, &first_token),
            None
        );
        let accepted = first_token.request().unwrap().clone();
        assert_eq!(accepted.0, "user_stop");
        store.record_turn_start(&first, "turn:first", None).unwrap();
        settlement.branch(&key).install(RunningTurn::new(
            "turn:first".into(),
            first_token.clone(),
            None,
            None,
        ));
        assert_eq!(
            settlement
                .request_stop(&first, Some("turn:first"), "owner_destroy")
                .unwrap(),
            ("turn:first".into(), true)
        );
        assert_eq!(
            settlement
                .request_stop(&first, Some("turn:first"), "user_stop")
                .unwrap(),
            ("turn:first".into(), false)
        );
        assert_eq!(
            settlement.request_prompt_stop(&store, &first, &first_token),
            None
        );
        assert_eq!(first_token.request(), Some(&accepted));

        let next = scope.with_turn("turn:next");
        let next_token = CancelToken::new();
        store.record_turn_start(&next, "turn:next", None).unwrap();
        settlement.branch(&key).install(RunningTurn::new(
            "turn:next".into(),
            next_token.clone(),
            None,
            None,
        ));
        let commit = settlement.commit_port(&next);
        assert!(matches!(
            commit(&next, TerminalState::Completed, &[]),
            pet_loop::SealDecision::Sealed
        ));
        assert_eq!(
            settlement.request_prompt_stop(&store, &next, &next_token),
            None
        );
        assert!(!next_token.is_cancelled());
        assert!(settlement
            .request_stop(&next, Some("turn:next"), "user_stop")
            .is_err());
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }
}
