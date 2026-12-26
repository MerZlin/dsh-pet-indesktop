//! Unified async input projection and wait for subtask results and exec terminals.
//!
//! Task results keep their existing durable truth (`StoreChildResults`): the same
//! `taskId@resultRevision` receipt is offered on the next request and marked accepted only
//! after that request is answered. Background process started/ended facts live in the same
//! branch event log (`background_journal`) and join the same projection with
//! `exec:<taskId>@<revision>` receipts through the same `accepted` call — there is no second
//! notification ledger.
//!
//! `wait` is notification-driven: task settlement, exec terminal, steering, and the turn's
//! cancel token end it. It never polls list tools, never consumes a receipt, and never appends
//! a completion event.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::ports::{
    AsyncInputKind, AsyncInputSource, AsyncWaitItem, AsyncWaitReadiness, AsyncWaitSelector, BoxFut,
    ChildAdoption, ChildPending, ChildResultSource, ChildTurnScope,
};
use pet_kernel::{CancelToken, Identity};
use pet_store::tasks::UnacceptedReceipt;
use pet_store::{BranchVisibility, Store, TaskResultRow};
use pet_tools::background::{BackgroundJournal, BackgroundProcesses, ExecAcceptedRecord};

use crate::background_journal::{
    exec_fact_consumed, read_exec_branch, ExecBranchState, ExecReceiptFact, PublishedNotifier,
    StoreBackgroundJournal, BACKGROUND_EVENT_KINDS,
};
use crate::child_results::{
    deferred_note, first_line_that_fits, page_overhead_tokens, PageBudget, StoreChildResults,
    ASYNC_ADOPTION_TOKEN_BUDGET, MIN_FACT_TOKENS, UNAVAILABLE_CHILD_RESULTS_HEADING,
};
use crate::task_messages::{
    accept_scope_receipt, read_task_branch, render_message_page, response_receipt, wake_response,
    GuidanceFact, ResponseFact, TaskMessageBranch, GUIDANCE_ACCEPTED_EVENT_KIND,
    GUIDANCE_EVENT_KIND, GUIDANCE_RECEIPT_PREFIX, RESPONSE_ACCEPTED_EVENT_KIND,
    RESPONSE_EVENT_KIND, RESPONSE_RECEIPT_PREFIX,
};
use crate::tasks::TaskService;

const EXEC_RECEIPT_PREFIX: &str = "exec:";
const EXEC_BLOCK_HEADING: &str = "## Background processes that finished";
const UNAVAILABLE_BLOCK_HEADING: &str = "## Async inputs temporarily unavailable";
const UNAVAILABLE_STATUS: &str = "unavailable";

/// `still_running` answer when the child-state read failed: not zero (which means "nothing to
/// wait for"), and not a made-up count. The closing wait treats this as an unconfirmed state.
pub const UNAVAILABLE_RUNNING: u64 = u64::MAX;

/// The whole async-input vocabulary of one branch, in one read.
///
/// The wait decides "which receipt arrived first" across lanes, and a per-lane ordinal cannot
/// answer that: the exec lane counts its own records, the message lane its own. One read of all
/// these kinds states every receipt's position in the branch's visible lineage, which is the
/// order the parent actually received the facts in.
fn async_lane_kinds() -> Vec<&'static str> {
    let mut kinds = vec![
        pet_store::tasks::TASK_RESULT_EVENT_KIND,
        pet_store::tasks::TASK_RESULT_ACCEPTED_EVENT_KIND,
        pet_store::tasks::ASYNC_CONSUMED_EVENT_KIND,
    ];
    kinds.extend_from_slice(BACKGROUND_EVENT_KINDS);
    kinds.extend_from_slice(&[
        GUIDANCE_EVENT_KIND,
        GUIDANCE_ACCEPTED_EVENT_KIND,
        RESPONSE_EVENT_KIND,
        RESPONSE_ACCEPTED_EVENT_KIND,
    ]);
    kinds
}

/// The receipt one lane record names, if it names one.
///
/// Only the records that *start* a fact carry a receipt: an acceptance or a consumption record
/// answers something already owed, so it never becomes a candidate of its own.
fn lane_receipt(kind: &str, payload: &serde_json::Value) -> Option<String> {
    match kind {
        pet_store::tasks::TASK_RESULT_EVENT_KIND => {
            let task_id = payload.get("taskId")?.as_str()?;
            let revision = payload.get("resultRevision")?.as_u64()?;
            Some(pet_store::tasks::result_receipt(task_id, revision))
        }
        // `BACKGROUND_EVENT_KINDS` is the journal's own ordered set; the terminal is the
        // record that owes a receipt (`background_ended`).
        _ if kind == BACKGROUND_EVENT_KINDS[1] => {
            let task_id = payload.get("taskId")?.as_str()?;
            let revision = payload.get("revision")?.as_u64()?;
            Some(format!("{EXEC_RECEIPT_PREFIX}{task_id}@{revision}"))
        }
        RESPONSE_EVENT_KIND => {
            let response_id = payload.get("responseId")?.as_str()?;
            let generation = payload.get("runGeneration")?.as_u64()?;
            Some(response_receipt(response_id, generation))
        }
        _ => None,
    }
}

/// The real lineage positions of every async fact one branch can see.
///
/// A receipt is ordered by the lineage position of the record that created it, not by its
/// position inside one lane. Orphan exec facts have no terminal record, so their inherited
/// start record supplies their position; a legacy result with no lane record at all is kept in
/// its own ascending fallback group instead of being ranked with `u64::MAX - position` (which
/// reversed it).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
struct LaneOrder {
    receipts: BTreeMap<String, u64>,
    exec_starts: BTreeMap<(String, u64), u64>,
}

fn lineage_offsets(visibility: &BranchVisibility) -> BTreeMap<String, u64> {
    let mut offsets = BTreeMap::new();
    let mut offset = 0u64;
    for segment in &visibility.segments {
        offsets.insert(segment.branch_id.clone(), offset);
        offset = offset.saturating_add(segment.last_sequence);
    }
    offsets
}

fn receipt_lane_order(
    events: &[pet_kernel::event::EventEnvelope],
    visibility: &BranchVisibility,
) -> LaneOrder {
    let offsets = lineage_offsets(visibility);
    let mut order = LaneOrder::default();
    for (index, event) in events.iter().enumerate() {
        let position = offsets
            .get(&event.identity.branch_id)
            .map(|offset| offset.saturating_add(event.sequence))
            .unwrap_or(index as u64);
        let Some(kind) = event.payload.get("kind").and_then(|kind| kind.as_str()) else {
            continue;
        };
        if let Some(receipt) = lane_receipt(kind, &event.payload) {
            order.receipts.entry(receipt).or_insert(position);
        }
        if kind == BACKGROUND_EVENT_KINDS[0] {
            if let (Some(task_id), Some(revision)) = (
                event.payload.get("taskId").and_then(|value| value.as_str()),
                event
                    .payload
                    .get("revision")
                    .and_then(|value| value.as_u64()),
            ) {
                order
                    .exec_starts
                    .entry((task_id.to_string(), revision))
                    .or_insert(position);
            }
        }
    }
    order
}

/// The order one candidate fact is compared by.
///
/// Real lineage positions order first. Facts with no lineage record (legacy index rows) form a
/// separate group ordered ascending by the order their lane projection returned them.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct CandidateOrder {
    group: u8,
    position: u64,
}

impl CandidateOrder {
    fn lineage(position: u64) -> CandidateOrder {
        CandidateOrder { group: 0, position }
    }

    fn fallback(position: u64) -> CandidateOrder {
        CandidateOrder { group: 1, position }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
struct SteeringKey {
    profile: String,
    session: String,
    branch: String,
    turn: String,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct SteeringEpoch {
    arrived: u64,
    drained: u64,
}

pub struct AsyncInputs {
    store: Store,
    task_results: StoreChildResults,
    changed: Arc<tokio::sync::Notify>,
    steering: Mutex<HashMap<SteeringKey, SteeringEpoch>>,
    waiting: Mutex<HashSet<String>>,
    /// The narrow exec/task-message projection for a branch, cached at the visibility
    /// coordinate it was built from.
    projection: BranchProjection,
    /// The task-result half of the same projection, cached at the same coordinate. The ledger
    /// is a branch lane, so a request that repeats the last read must not page it again;
    /// acceptance is a write to the result index rather than a new branch event, so a recorded
    /// acceptance bumps `accepted` and invalidates this half by itself.
    task_cache: Mutex<HashMap<(String, String), TaskAdoptionEntry>>,
    /// The order an adoption computation started in, so a slow older read cannot replace the
    /// page a later one already stored.
    adoption_seq: AtomicU64,
    accepted: AtomicU64,
    /// How many notification wakes a wait loop has processed and finished rechecking.
    rechecks: AtomicU64,
    /// How many times a wait loop finished a check and is about to suspend on its notification.
    wait_ready: AtomicU64,
    /// The token budget one request may spend on this source's whole block. Bounded, because
    /// an unread set larger than the window is a request that can never be sent.
    adoption_budget: u64,
    /// Live durable fanout used when this source publishes an acceptance fact.
    published: Option<PublishedNotifier>,
}

/// One branch's task-result adoption, cached at the visibility and acceptance it was read at.
struct TaskAdoptionEntry {
    visibility: BranchVisibility,
    /// The store-side order of this read: an older computation never replaces a newer entry.
    generation: u64,
    accepted: u64,
    adoption: Option<ChildAdoption>,
    /// Facts the cached page left for a later request; replaying the page has to replay this
    /// too, or the "more is pending" note would disappear on a second assembly of the same
    /// request.
    deferred: usize,
}

enum TaskAdoptionRead {
    Hit(Option<ChildAdoption>),
    Computed {
        generation: u64,
        accepted: u64,
        adoption: Option<ChildAdoption>,
        deferred: usize,
    },
}

/// The two narrow lanes (`exec` terminals, durable task messages) one branch's async
/// projection is built from.
pub struct BranchLanes {
    pub exec: ExecBranchState,
    pub messages: TaskMessageBranch,
}

/// Reads both narrow lanes of one branch.
///
/// The production reader calls the store's lane queries. Tests replace it to inject a failed or
/// slow read: the projection's cache and availability rules have to hold for any reader, and
/// the only way to exercise them is to own the read.
pub trait BranchLaneReader: Send + Sync {
    fn read(&self, store: &Store, session_id: &str, branch_id: &str)
        -> Result<BranchLanes, String>;
}

struct StoreLanes;

impl BranchLaneReader for StoreLanes {
    fn read(
        &self,
        store: &Store,
        session_id: &str,
        branch_id: &str,
    ) -> Result<BranchLanes, String> {
        Ok(BranchLanes {
            exec: read_exec_branch(store, session_id, branch_id)?,
            messages: read_task_branch(store, session_id, branch_id)?,
        })
    }
}

#[derive(Clone)]
struct ProjectionViews {
    exec: Arc<ExecBranchState>,
    messages: Arc<TaskMessageBranch>,
    order: Arc<LaneOrder>,
}

#[derive(Clone)]
struct ProjectionEntry {
    visibility: BranchVisibility,
    /// The order this computation started in. A read that started before a newer entry landed
    /// must not replace it, even when it finishes later.
    generation: u64,
    views: ProjectionViews,
}

/// A branch's exec/task-message projection, cached per visibility coordinate.
///
/// Four rules keep the cache from inventing facts:
///
/// * a failed read is never cached and never replaces an earlier good entry (a read failure is
///   not the fact "this branch has no lanes"), so recovery is visible on the next read even
///   when no event was published in between;
/// * an entry is only labelled with a coordinate read *before* its lanes, so a reused entry
///   never claims to include a record it could not have seen;
/// * the coordinate is the branch's whole visibility (watermark, fork chain with cuts, retained
///   floors, history boundary), not its own watermark — an empty forked branch inherits its
///   parent's lanes while its own watermark stays 0 for ever;
/// * a slow computation that started before a newer entry was stored does not overwrite it —
///   the newer entry is what the caller gets.
struct BranchProjection {
    store: Store,
    cache: Mutex<HashMap<(String, String), ProjectionEntry>>,
    lanes: Arc<dyn BranchLaneReader>,
    generation: AtomicU64,
}

impl BranchProjection {
    fn new(store: Store) -> BranchProjection {
        BranchProjection {
            store,
            cache: Mutex::new(HashMap::new()),
            lanes: Arc::new(StoreLanes),
            generation: AtomicU64::new(0),
        }
    }

    fn with_lane_reader(mut self, lanes: Arc<dyn BranchLaneReader>) -> BranchProjection {
        self.lanes = lanes;
        self
    }

    /// The projection at `visibility`, which the caller read before asking.
    ///
    /// A lane read that crosses a visibility change is discarded (`Ok(None)`) instead of being
    /// stored under the old label: a cache key is only trusted when the coordinate read before
    /// the lanes still equals the coordinate read after them. The caller re-reads and re-decides.
    fn load_at(
        &self,
        visibility: &BranchVisibility,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Option<ProjectionViews>, String> {
        let key = (session_id.to_string(), branch_id.to_string());
        if let Some(entry) = self
            .cache
            .lock()
            .expect("branch projection cache")
            .get(&key)
        {
            if &entry.visibility == visibility {
                return Ok(Some(entry.views.clone()));
            }
        }
        let generation = self.generation.fetch_add(1, Ordering::SeqCst);
        let lanes = self.lanes.read(&self.store, session_id, branch_id)?;
        // The receipt order comes from the same lane read the wait decides on, so a branch
        // whose lanes are unreadable reports that instead of ordering half a projection.
        let events = self
            .store
            .branch_lane_events_in_lineage(session_id, branch_id, &async_lane_kinds())
            .map_err(|error| format!("the async lane order could not be read: {error}"))?;
        let after = self
            .store
            .branch_visibility(session_id, branch_id)
            .map_err(|error| format!("the branch visibility could not be re-read: {error}"))?;
        if &after != visibility {
            return Ok(None);
        }
        let entry = ProjectionEntry {
            visibility: visibility.clone(),
            generation,
            views: ProjectionViews {
                exec: Arc::new(lanes.exec),
                messages: Arc::new(lanes.messages),
                order: Arc::new(receipt_lane_order(&events, visibility)),
            },
        };
        let mut cache = self.cache.lock().expect("branch projection cache");
        if let Some(existing) = cache.get(&key) {
            if existing.generation > entry.generation {
                if &existing.visibility == visibility {
                    return Ok(Some(existing.views.clone()));
                }
                return Ok(None);
            }
        }
        cache.insert(key, entry.clone());
        Ok(Some(entry.views))
    }
}

/// The child runner's next-request source: coordinator guidance for its own task run plus its
/// branch's exec terminals and messages, through the same projection and receipt paths the
/// parent uses.
pub struct ChildAsyncInputs {
    store: Store,
    task_id: String,
    run_generation: u64,
    projection: BranchProjection,
    published: Option<PublishedNotifier>,
}

impl ChildAsyncInputs {
    pub fn new(
        store: Store,
        task_id: impl Into<String>,
        run_generation: u64,
        published: Option<PublishedNotifier>,
    ) -> ChildAsyncInputs {
        ChildAsyncInputs {
            projection: BranchProjection::new(store.clone()),
            store,
            task_id: task_id.into(),
            run_generation,
            published,
        }
    }
}

struct WaitGuard<'a> {
    inputs: &'a AsyncInputs,
    key: String,
}

impl Drop for WaitGuard<'_> {
    fn drop(&mut self) {
        self.inputs
            .waiting
            .lock()
            .expect("wait state")
            .remove(&self.key);
    }
}

enum Check {
    Ready(AsyncWaitReadiness),
    Wait,
}

impl AsyncInputs {
    pub fn new(
        store: Store,
        tasks: Arc<TaskService>,
        background: Arc<BackgroundProcesses>,
    ) -> AsyncInputs {
        let changed = Arc::new(tokio::sync::Notify::new());
        let task_notify = Arc::clone(&changed);
        tasks.observe_changes(Arc::new(move || {
            task_notify.notify_waiters();
        }));
        let background_notify = Arc::clone(&changed);
        background.observe_changes(Arc::new(move || background_notify.notify_waiters()));
        // Constructing a projection is a read. Settling open starts belongs to the process that
        // owns them (`Harness::open`), because a second component that merely reads the same
        // branch must not write a terminal fact about a run somebody else is still finishing.
        AsyncInputs {
            task_results: StoreChildResults::new(store.clone()),
            projection: BranchProjection::new(store.clone()),
            task_cache: Mutex::new(HashMap::new()),
            adoption_seq: AtomicU64::new(0),
            accepted: AtomicU64::new(0),
            rechecks: AtomicU64::new(0),
            wait_ready: AtomicU64::new(0),
            adoption_budget: ASYNC_ADOPTION_TOKEN_BUDGET,
            store,
            changed,
            steering: Mutex::new(HashMap::new()),
            waiting: Mutex::new(HashSet::new()),
            published: None,
        }
    }

    /// One request's token budget for this source's whole block.
    ///
    /// The default is the product's share of a window (`ASYNC_ADOPTION_TOKEN_BUDGET`); tests
    /// set it small so the paging boundary is reachable without a 40 KiB fixture.
    pub fn with_token_budget(mut self, tokens: u64) -> AsyncInputs {
        self.adoption_budget = tokens;
        self
    }

    /// Attaches the process's live durable fanout so acceptance facts written by this source
    /// are delivered to subscribers exactly once, in sequence order.
    pub fn with_published_notifier(mut self, notifier: PublishedNotifier) -> AsyncInputs {
        self.published = Some(notifier);
        self
    }

    /// Replaces the narrow lane reads (a test seam for failed and slow reads).
    ///
    /// Production never calls this: the store's lane queries are the only reader. It exists so
    /// the cache and availability rules below can be exercised against a read that fails once
    /// and a computation that finishes after a newer entry has landed.
    #[doc(hidden)]
    pub fn with_lane_reader(mut self, lanes: Arc<dyn BranchLaneReader>) -> AsyncInputs {
        self.projection = self.projection.with_lane_reader(lanes);
        self
    }

    /// The task-result half of this source's page, read at most once per branch state.
    ///
    /// A scope with no turn is a caller that has not started one, and the ledger is the place
    /// that decides it: such a call is never cached, so the rule stays in one place and a later
    /// caller with a turn is not served an answer that was made for a different question.
    ///
    /// The cached value is the **page**, which is stable for as long as the ledger and the
    /// acceptance count are: re-assembling one request (a catalog degradation, a semantic
    /// summary) must not show different facts than the request it is rebuilding, and nothing
    /// is accepted until that request is answered.
    ///
    /// The key is the branch's whole visibility, not its watermark: a forked, empty branch
    /// inherits results while its own watermark stays 0, and only the visibility coordinate
    /// notices the declaration that made them visible.
    fn task_adoption_read(
        &self,
        visibility: &BranchVisibility,
        scope: &ChildTurnScope,
        accepted: u64,
        budget: &mut PageBudget,
    ) -> TaskAdoptionRead {
        let key = (scope.session_id.clone(), scope.branch_id.clone());
        if let Some(entry) = self
            .task_cache
            .lock()
            .expect("task adoption cache")
            .get(&key)
        {
            if &entry.visibility == visibility && entry.accepted == accepted {
                if let Some(adoption) = &entry.adoption {
                    budget.charge(pet_context::estimate_tokens(&adoption.text));
                }
                budget.defer(entry.deferred);
                return TaskAdoptionRead::Hit(entry.adoption.clone());
            }
        }
        let generation = self.adoption_generation();
        let before = budget.deferred();
        let adoption = self.task_results.adopted_within(scope, budget);
        let deferred = budget.deferred() - before;
        TaskAdoptionRead::Computed {
            generation,
            accepted,
            adoption,
            deferred,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn commit_task_adoption(
        &self,
        key: (String, String),
        visibility: BranchVisibility,
        generation: u64,
        accepted: u64,
        adoption: Option<ChildAdoption>,
        deferred: usize,
        budget_before: PageBudget,
        budget: &mut PageBudget,
    ) -> Result<Option<ChildAdoption>, ()> {
        if adoption
            .as_ref()
            .is_some_and(|adoption| adoption.text.starts_with(UNAVAILABLE_CHILD_RESULTS_HEADING))
        {
            return Ok(adoption);
        }
        let mut cache = self.task_cache.lock().expect("task adoption cache");
        if let Some(existing) = cache.get(&key) {
            // A computation that started before a newer entry landed does not replace it, and
            // the caller gets the newer page — provided that page is at the same coordinate.
            if existing.generation > generation {
                if existing.visibility != visibility {
                    return Err(());
                }
                *budget = budget_before;
                if let Some(adoption) = &existing.adoption {
                    budget.charge(pet_context::estimate_tokens(&adoption.text));
                }
                budget.defer(existing.deferred);
                return Ok(existing.adoption.clone());
            }
        }
        cache.insert(
            key,
            TaskAdoptionEntry {
                visibility,
                generation,
                accepted,
                adoption: adoption.clone(),
                deferred,
            },
        );
        Ok(adoption)
    }

    /// How many notification wakes this source's waits have finished reprocessing.
    #[doc(hidden)]
    pub fn wait_rechecks(&self) -> u64 {
        self.rechecks.load(Ordering::SeqCst)
    }

    /// How many times a wait reached its suspension point after a complete check.
    #[doc(hidden)]
    pub fn wait_ready_count(&self) -> u64 {
        self.wait_ready.load(Ordering::SeqCst)
    }

    /// The order one adoption computation started in, taken before its read.
    fn adoption_generation(&self) -> u64 {
        self.adoption_seq.fetch_add(1, Ordering::SeqCst)
    }

    pub fn child_results(self: &Arc<Self>) -> Arc<dyn ChildResultSource> {
        Arc::clone(self) as Arc<dyn ChildResultSource>
    }

    pub fn async_inputs(self: &Arc<Self>) -> Arc<dyn AsyncInputSource> {
        Arc::clone(self) as Arc<dyn AsyncInputSource>
    }

    fn take_steering(&self, identity: &Identity) -> bool {
        self.steering
            .lock()
            .expect("steering state")
            .get(&steering_key(identity))
            .is_some_and(|epoch| epoch.arrived > epoch.drained)
    }

    /// How many turn epochs this process is remembering, for the test that pins the map's
    /// growth: one scope must not grow with the number of turns it served.
    #[doc(hidden)]
    pub fn steering_epochs(&self) -> usize {
        self.steering.lock().expect("steering state").len()
    }

    fn record_steering_arrival(&self, identity: &Identity, generation: Option<u64>) {
        let mut steering = self.steering.lock().expect("steering state");
        let key = steering_key(identity);
        let epoch = steering.entry(key.clone()).or_default();
        match generation {
            Some(generation) => epoch.arrived = epoch.arrived.max(generation),
            None => {
                let next = epoch.arrived.max(epoch.drained).saturating_add(1);
                epoch.arrived = next;
            }
        }
        prune_drained_turns(&mut steering, &key);
        drop(steering);
        self.changed.notify_waiters();
    }

    fn record_steering_drained(&self, identity: &Identity, generation: Option<u64>) {
        let mut steering = self.steering.lock().expect("steering state");
        let key = steering_key(identity);
        let epoch = steering.entry(key.clone()).or_default();
        match generation {
            Some(generation) => epoch.drained = epoch.drained.max(generation),
            None => epoch.drained = epoch.drained.max(epoch.arrived),
        }
        prune_drained_turns(&mut steering, &key);
    }

    /// The narrow view `wait` decides on: who is still running, and which receipts the parent
    /// has not been shown yet.
    ///
    /// Neither question needs a row's brief, model binding or summary, so neither read
    /// materialises one. A store read that fails is not the fact "no children / no results":
    /// the caller answers unavailable instead of Idle or Unknown.
    ///
    /// The receipts are read first and the running children last. Every other part of a wait
    /// decision is append-only (lane records, receipts, acceptances), so reads taken in any
    /// order describe the state at the instant of the last of them; the `task_children` table
    /// is the one part whose rows are *rewritten*, and reading it last is what keeps the
    /// combination of the whole decision a state that really existed.
    fn wait_view(&self, session_id: &str, branch_id: &str) -> Result<WaitView, String> {
        let unaccepted = self
            .store
            .task_unaccepted_receipts_in_scope(session_id, branch_id)
            .map_err(|error| format!("the unaccepted receipts could not be read: {error}"))?;
        let running = self
            .store
            .task_running_children_in_scope(session_id, branch_id)
            .map_err(|error| format!("the running children could not be read: {error}"))?;
        Ok(WaitView {
            running,
            unaccepted,
        })
    }

    /// Everything one wait decision reads, over one visibility coordinate.
    fn wait_scope<'a>(
        &'a self,
        identity: &'a Identity,
        view: &'a WaitView,
        lanes: Option<&'a ProjectionViews>,
        unavailable: Option<String>,
    ) -> WaitScope<'a> {
        WaitScope {
            store: &self.store,
            view,
            lanes,
            session_id: &identity.session_id,
            branch_id: &identity.branch_id,
            unavailable,
        }
    }

    /// The wait decision at one visibility coordinate, verified stable around the read.
    ///
    /// Every read of the decision (lanes, task receipts, running children) happens between two
    /// reads of the branch's full visibility coordinate. If the coordinate changed, the
    /// combination is discarded and the decision is re-taken instead of returning a state no
    /// instant ever had.
    fn check_at(
        &self,
        identity: &Identity,
        selector: &AsyncWaitSelector,
        saw_running: &mut bool,
    ) -> (Check, Option<BranchVisibility>) {
        loop {
            let visibility = match self
                .store
                .branch_visibility(&identity.session_id, &identity.branch_id)
            {
                Ok(visibility) => visibility,
                Err(error) => {
                    return (
                        Check::Ready(unavailable_item(format!(
                            "the branch visibility could not be read: {error}"
                        ))),
                        None,
                    )
                }
            };
            // The lanes first, the task view last: see `wait_view` for why the rewritten table
            // is the last read of the decision.
            let branch =
                self.projection
                    .load_at(&visibility, &identity.session_id, &identity.branch_id);
            let view = self.wait_view(&identity.session_id, &identity.branch_id);
            let after = match self
                .store
                .branch_visibility(&identity.session_id, &identity.branch_id)
            {
                Ok(after) => after,
                Err(error) => {
                    return (
                        Check::Ready(unavailable_item(format!(
                            "the branch visibility could not be re-read: {error}"
                        ))),
                        None,
                    )
                }
            };
            if after != visibility {
                continue;
            }
            let check = match (view, branch) {
                (Ok(view), Ok(Some(lanes))) => {
                    let scope = self.wait_scope(identity, &view, Some(&lanes), None);
                    decide(&scope, selector, saw_running)
                }
                (Ok(_view), Ok(None)) => continue,
                (Ok(view), Err(error)) => {
                    // A task completion that does not need the half that could not be read still
                    // answers the wait: an unreadable exec lane must not hide a finished child.
                    let scope = self.wait_scope(identity, &view, None, Some(error.clone()));
                    match decide(&scope, selector, saw_running) {
                        Check::Ready(readiness) => Check::Ready(readiness),
                        Check::Wait => Check::Ready(unavailable_item(error)),
                    }
                }
                (Err(error), Ok(_)) => Check::Ready(unavailable_item(error)),
                (Err(error), Err(branch)) => {
                    Check::Ready(unavailable_item(format!("{error}; {branch}")))
                }
            };
            // `decide` reads exact/latest result rows and child state; a clear/retention
            // boundary landing during those detail reads would make the answer describe a
            // snapshot that no longer exists. Re-check the coordinate after it returns.
            let after_details = match self
                .store
                .branch_visibility(&identity.session_id, &identity.branch_id)
            {
                Ok(after) => after,
                Err(error) => {
                    return (
                        Check::Ready(unavailable_item(format!(
                            "the branch visibility could not be re-read after the decision: {error}"
                        ))),
                        None,
                    )
                }
            };
            if after_details != visibility {
                continue;
            }
            return (check, Some(visibility));
        }
    }
}

/// The narrow task view a wait decides on.
struct WaitView {
    /// Children still running in this scope (ids only).
    running: Vec<String>,
    /// Receipts the parent has not been shown yet, in the order the branch recorded them.
    unaccepted: Vec<UnacceptedReceipt>,
}

/// One wait decision's inputs at one visibility coordinate.
struct WaitScope<'a> {
    store: &'a Store,
    view: &'a WaitView,
    /// `None` when the branch lanes could not be read; `unavailable` then says why.
    lanes: Option<&'a ProjectionViews>,
    session_id: &'a str,
    branch_id: &'a str,
    unavailable: Option<String>,
}

/// The lane a candidate receipt came from. The wait compares receipts from different lanes, so
/// each carries its lane as the last tie-break of the same order.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Lane {
    Task,
    Exec,
    Message,
}

enum Candidate<'a> {
    Task(&'a UnacceptedReceipt),
    Exec(&'a ExecReceiptFact),
    Message(&'a ResponseFact),
}

/// The wait decision over one projection.
fn decide(scope: &WaitScope<'_>, selector: &AsyncWaitSelector, saw_running: &mut bool) -> Check {
    pet_kernel::failpoint::hit("async.wait.decide_before_details");
    match selector {
        AsyncWaitSelector::Id(id) => decide_id(scope, id, saw_running),
        AsyncWaitSelector::Any => decide_any(scope, saw_running),
        AsyncWaitSelector::Progress => Check::Wait,
    }
}

fn decide_id(scope: &WaitScope<'_>, id: &str, saw_running: &mut bool) -> Check {
    // A blocker/finding this task already sent is still valid when the task ends, including
    // when it ends by cancellation: the terminal branch must not swallow it.
    if let Some(lanes) = scope.lanes {
        if let Some(fact) = wake_response(&lanes.messages, Some(id)) {
            return Check::Ready(response_item(fact));
        }
    }
    // A receipt that already landed is a fact about this task; a newer revision does not
    // un-land it and a newer run does not make it unread.
    if let Some(receipt) = scope
        .view
        .unaccepted
        .iter()
        .find(|receipt| receipt.task_id == id && receipt.kind != "cancelled")
    {
        return task_receipt_check(scope, receipt);
    }
    if scope.view.running.iter().any(|task| task == id) {
        *saw_running = true;
        return Check::Wait;
    }
    match scope
        .store
        .task_latest_result_in_scope(scope.session_id, scope.branch_id, id)
    {
        Err(error) => {
            return Check::Ready(unavailable_item(format!(
                "the task result could not be read: {error}"
            )))
        }
        Ok(Some(row)) => return task_terminal_row_check(scope, id, &row),
        Ok(None) => {}
    }
    match scope
        .store
        .task_child_state_in_scope(scope.session_id, scope.branch_id, id)
    {
        Err(error) => {
            return Check::Ready(unavailable_item(format!(
                "the task state could not be read: {error}"
            )))
        }
        Ok(Some(state)) => {
            return match state.as_str() {
                "settled" => Check::Ready(task_item(id, "settled", None, None)),
                "unknown" => Check::Ready(task_item(id, "unknown", None, None)),
                _ => Check::Wait,
            }
        }
        Ok(None) => {}
    }
    let Some(lanes) = scope.lanes else {
        return Check::Ready(unavailable_item(
            scope
                .unavailable
                .clone()
                .unwrap_or_else(|| "the branch projection could not be read".to_string()),
        ));
    };
    let open = lanes.exec.running.get(id).copied();
    let latest_ended = lanes
        .exec
        .facts
        .iter()
        .filter(|fact| fact.task_id == id)
        .max_by_key(|fact| fact.revision);
    if open.is_some_and(|revision| latest_ended.is_none_or(|fact| revision > fact.revision)) {
        *saw_running = true;
        return Check::Wait;
    }
    if let Some(fact) = latest_ended {
        return exec_terminal_check(fact, &lanes.exec.consumed);
    }
    Check::Ready(AsyncWaitReadiness::Unknown)
}

fn decide_any(scope: &WaitScope<'_>, saw_running: &mut bool) -> Check {
    let order = scope.lanes.map(|lanes| &*lanes.order);
    let mut best: Option<(CandidateOrder, Lane, String, Candidate<'_>)> = None;
    for (position, receipt) in scope.view.unaccepted.iter().enumerate() {
        if receipt.kind == "cancelled" {
            continue;
        }
        let key = pet_store::tasks::result_receipt(&receipt.task_id, receipt.result_revision);
        let order = order
            .and_then(|order| order.receipts.get(&key).copied())
            .map(CandidateOrder::lineage)
            .unwrap_or_else(|| CandidateOrder::fallback(position as u64));
        consider(&mut best, order, Lane::Task, &key, Candidate::Task(receipt));
    }
    if let Some(lanes) = scope.lanes {
        for (position, fact) in lanes.exec.facts.iter().enumerate() {
            if exec_fact_consumed(fact, &lanes.exec.consumed) || fact.status == "cancelled" {
                continue;
            }
            let order = order
                .and_then(|order| {
                    if fact.orphaned {
                        order
                            .exec_starts
                            .get(&(fact.task_id.clone(), fact.revision))
                            .copied()
                            .or_else(|| order.receipts.get(&fact.receipt).copied())
                    } else {
                        order.receipts.get(&fact.receipt).copied()
                    }
                })
                .map(CandidateOrder::lineage)
                .unwrap_or_else(|| CandidateOrder::fallback(position as u64));
            consider(
                &mut best,
                order,
                Lane::Exec,
                &fact.receipt,
                Candidate::Exec(fact),
            );
        }
        for (position, fact) in lanes.messages.responses.iter().enumerate() {
            if fact.accepted
                || lanes.messages.consumed.contains(&fact.receipt)
                || !matches!(fact.response_kind.as_str(), "blocker" | "finding")
            {
                continue;
            }
            let order = order
                .and_then(|order| order.receipts.get(&fact.receipt).copied())
                .map(CandidateOrder::lineage)
                .unwrap_or_else(|| CandidateOrder::fallback(position as u64));
            consider(
                &mut best,
                order,
                Lane::Message,
                &fact.receipt,
                Candidate::Message(fact),
            );
        }
    }
    if let Some((_, _, _, candidate)) = best {
        return Check::Ready(candidate_item(scope, candidate));
    }
    let exec_running = scope
        .lanes
        .is_some_and(|lanes| !lanes.exec.running.is_empty());
    if !scope.view.running.is_empty() || exec_running {
        *saw_running = true;
        return Check::Wait;
    }
    if *saw_running {
        // Work was running and ended without a completion (for example, all of it was
        // cancelled). Cancellation must not manufacture a completion wake.
        return Check::Wait;
    }
    if scope.lanes.is_none() {
        return Check::Ready(unavailable_item(
            scope
                .unavailable
                .clone()
                .unwrap_or_else(|| "the branch projection could not be read".to_string()),
        ));
    }
    Check::Ready(AsyncWaitReadiness::Idle)
}

fn consider<'a>(
    best: &mut Option<(CandidateOrder, Lane, String, Candidate<'a>)>,
    order: CandidateOrder,
    lane: Lane,
    receipt: &str,
    candidate: Candidate<'a>,
) {
    let replace = match best {
        None => true,
        Some((seen_order, seen_lane, seen_receipt, _)) => {
            (order, lane, receipt) < (*seen_order, *seen_lane, seen_receipt.as_str())
        }
    };
    if replace {
        *best = Some((order, lane, receipt.to_string(), candidate));
    }
}

fn candidate_item(scope: &WaitScope<'_>, candidate: Candidate<'_>) -> AsyncWaitReadiness {
    match candidate {
        Candidate::Task(receipt) => task_receipt_item(scope, receipt),
        Candidate::Exec(fact) => {
            let consumed = scope
                .lanes
                .map(|lanes| lanes.exec.consumed.clone())
                .unwrap_or_default();
            exec_item(fact, &consumed)
        }
        Candidate::Message(fact) => response_item(fact),
    }
}

fn task_receipt_check(scope: &WaitScope<'_>, receipt: &UnacceptedReceipt) -> Check {
    Check::Ready(task_receipt_item(scope, receipt))
}

/// One unaccepted receipt as the wait reports it: the receipt names the fact, and the row
/// behind it (read by exact revision, one row) carries the summary and the read reference.
fn task_receipt_item(scope: &WaitScope<'_>, receipt: &UnacceptedReceipt) -> AsyncWaitReadiness {
    let key = pet_store::tasks::result_receipt(&receipt.task_id, receipt.result_revision);
    match scope.store.task_result_in_scope(
        scope.session_id,
        scope.branch_id,
        &receipt.task_id,
        receipt.result_revision,
    ) {
        Ok(Some(row)) => task_item(&receipt.task_id, &row.kind, Some(&row), Some(key)),
        // The lane record names the fact; a missing index row is not a reason to drop it.
        Ok(None) => task_item(&receipt.task_id, &receipt.kind, None, Some(key)),
        Err(error) => unavailable_item(format!("the task result could not be read: {error}")),
    }
}

fn task_terminal_row_check(scope: &WaitScope<'_>, task_id: &str, row: &TaskResultRow) -> Check {
    if row.kind == "cancelled" {
        return Check::Wait;
    }
    let receipt = scope
        .view
        .unaccepted
        .iter()
        .find(|receipt| {
            receipt.task_id == task_id && receipt.result_revision == row.result_revision
        })
        .map(|receipt| pet_store::tasks::result_receipt(&receipt.task_id, receipt.result_revision));
    Check::Ready(task_item(task_id, &row.kind, Some(row), receipt))
}

fn task_item(
    task_id: &str,
    status: &str,
    result: Option<&TaskResultRow>,
    receipt: Option<String>,
) -> AsyncWaitReadiness {
    let (summary, references) = match result {
        Some(row) => (row.summary.clone(), vec![row.result_ref.clone()]),
        None => (String::new(), Vec::new()),
    };
    AsyncWaitReadiness::Item(AsyncWaitItem {
        kind: AsyncInputKind::Task,
        task_id: task_id.to_string(),
        status: status.to_string(),
        receipt,
        summary,
        references,
    })
}

fn response_item(fact: &ResponseFact) -> AsyncWaitReadiness {
    AsyncWaitReadiness::Item(AsyncWaitItem {
        kind: AsyncInputKind::Message,
        task_id: fact.task_id.clone(),
        status: fact.response_kind.clone(),
        receipt: Some(fact.receipt.clone()),
        summary: fact.summary.clone(),
        references: vec![fact.response_id.clone()],
    })
}

fn combine_adoptions(
    blocks: impl IntoIterator<Item = Option<ChildAdoption>>,
) -> Option<ChildAdoption> {
    let mut combined: Option<ChildAdoption> = None;
    for block in blocks {
        let Some(block) = block.filter(|block| !block.text.trim().is_empty()) else {
            continue;
        };
        match &mut combined {
            Some(existing) => {
                existing.text.push_str("\n\n");
                existing.text.push_str(&block.text);
                existing.refs.extend(block.refs);
            }
            None => combined = Some(block),
        }
    }
    combined
}

const EXEC_NOTE: &str = "\n\nThese background processes you started with `exec.start` have \
    ended. Each line names the process id, terminal status and output log references; read a \
    log with `blob.read` (or check `exec.list` for the current view). Treat this as information \
    about work you started, not a new user request.";

/// The compact form of one exec fact: its identity, status and log references, with the
/// variable program text the only field the caller may shorten.
fn render_exec_fact_compact(fact: &ExecReceiptFact, program: &str) -> String {
    let mut logs = String::new();
    if let Some(blob) = &fact.stdout_ref {
        logs.push_str(&format!(" stdout:{}", blob.blob_id));
    }
    if let Some(blob) = &fact.stderr_ref {
        logs.push_str(&format!(" stderr:{}", blob.blob_id));
    }
    format!(
        "- `{}` (exec, {}: {}{})",
        fact.task_id, fact.status, program, logs
    )
}

/// The exec terminals a page can hold, charged to `budget`.
///
/// An exec line is short (an id, a status, and where the logs are), so the page is bounded by
/// how many fit. The first one is shown only when its minimal readable form fits, shrinking
/// its variable fields first; when even that does not fit the whole lane is deferred without
/// a receipt, so a page never confirms a fact it could not show.
fn exec_adoption_within(state: &ExecBranchState, budget: &mut PageBudget) -> Option<ChildAdoption> {
    let facts: Vec<&ExecReceiptFact> = state
        .facts
        .iter()
        .filter(|fact| !exec_fact_consumed(fact, &state.consumed) && fact.status != "cancelled")
        .collect();
    if facts.is_empty() {
        return None;
    }
    let mut text = String::from(EXEC_BLOCK_HEADING);
    text.push_str(EXEC_NOTE);
    let heading = pet_context::estimate_tokens(&text);
    if budget.remaining() < heading + MIN_FACT_TOKENS {
        budget.defer(facts.len());
        return None;
    }
    let room = budget.remaining() - heading;
    let first = facts[0];
    let full_first = format!("\n\n{}", render_exec_fact(first));
    let full_first_cost = pet_context::estimate_tokens(&full_first);
    let (first_line, first_cost) = if full_first_cost <= room {
        (full_first, full_first_cost)
    } else {
        let render = |program: &str| format!("\n\n{}", render_exec_fact_compact(first, program));
        let Some(fitted) = first_line_that_fits(&render, &first.program, room) else {
            budget.defer(facts.len());
            return None;
        };
        let cost = pet_context::estimate_tokens(&fitted);
        (fitted, cost)
    };
    budget.charge(heading);
    budget.charge(first_cost);
    text.push_str(&first_line);
    let mut refs = Vec::with_capacity(facts.len());
    refs.push(first.receipt.clone());
    for fact in &facts[1..] {
        let line = format!("\n\n{}", render_exec_fact(fact));
        let cost = pet_context::estimate_tokens(&line);
        if cost <= budget.remaining() {
            budget.charge(cost);
            text.push_str(&line);
            refs.push(fact.receipt.clone());
            continue;
        }
        budget.defer(facts.len() - refs.len());
        break;
    }
    Some(ChildAdoption { text, refs })
}

/// The identity of an acceptance written now: the consuming scope under this store's current
/// instance and the target branch's history-domain backend, never the instance epoch of the
/// terminal fact that started the process.
fn exec_acceptance_identity(store: &Store, scope: &ChildTurnScope) -> Result<Identity, String> {
    let epoch = store.instance_epoch();
    let backend = crate::task_messages::target_backend(store, &scope.session_id, &scope.branch_id)?;
    let mut identity = Identity::new(
        store.profile_id(),
        &format!("instance:{epoch}"),
        epoch,
        &backend,
        &scope.session_id,
        &scope.branch_id,
    );
    if !scope.turn_id.trim().is_empty() {
        identity.turn_id = Some(scope.turn_id.clone());
    }
    Ok(identity)
}

/// Records acceptance for `exec:<taskId>@<revision>` receipts on one branch.
///
/// A branch whose exec lane cannot be read right now records nothing: the receipt stays
/// pending, so the next request offers it again rather than losing it.
fn accept_exec_receipts(
    store: &Store,
    published: Option<&PublishedNotifier>,
    scope: &ChildTurnScope,
    keys: &[(String, u64)],
) {
    let Ok(state) = read_exec_branch(store, &scope.session_id, &scope.branch_id) else {
        return;
    };
    let journal = match published {
        Some(notifier) => {
            StoreBackgroundJournal::with_notifier(store.clone(), Arc::clone(notifier))
        }
        None => StoreBackgroundJournal::new(store.clone()),
    };
    let identity = match exec_acceptance_identity(store, scope) {
        Ok(identity) => identity,
        Err(error) => {
            eprintln!("pet-harness: exec receipts were not accepted: {error}");
            return;
        }
    };
    for (task_id, revision) in keys {
        let Some(fact) = state
            .facts
            .iter()
            .find(|fact| fact.task_id == *task_id && fact.revision == *revision)
        else {
            continue;
        };
        if fact.accepted {
            continue;
        }
        if let Err(error) = journal.accepted(&ExecAcceptedRecord {
            identity: identity.clone(),
            task_id: task_id.clone(),
            revision: *revision,
        }) {
            eprintln!(
                "pet-harness: exec receipt {task_id}@{revision} acceptance was not recorded: {error}"
            );
        }
    }
}

/// One `accepted` call's receipts, sorted by the ledger that owns them.
#[derive(Default)]
struct ReceiptParts {
    task_refs: Vec<String>,
    exec_keys: Vec<(String, u64)>,
    message_refs: Vec<String>,
}

fn partition_receipts(refs: &[String]) -> ReceiptParts {
    let mut parts = ReceiptParts::default();
    for receipt in refs {
        if let Some(rest) = receipt.strip_prefix(EXEC_RECEIPT_PREFIX) {
            if let Some((task_id, revision)) = rest.rsplit_once('@') {
                if let Ok(revision) = revision.parse::<u64>() {
                    parts.exec_keys.push((task_id.to_string(), revision));
                }
            }
        } else if receipt.starts_with(GUIDANCE_RECEIPT_PREFIX)
            || receipt.starts_with(RESPONSE_RECEIPT_PREFIX)
        {
            parts.message_refs.push(receipt.clone());
        } else {
            parts.task_refs.push(receipt.clone());
        }
    }
    parts
}

/// A wake that reports a projection it could not read. It is a diagnostic, never a completion:
/// `wait` renders it as an explicit failure and nothing is consumed.
fn unavailable_item(reason: String) -> AsyncWaitReadiness {
    AsyncWaitReadiness::Item(AsyncWaitItem {
        kind: AsyncInputKind::Unavailable,
        task_id: String::new(),
        status: UNAVAILABLE_STATUS.to_string(),
        receipt: None,
        summary: reason,
        references: Vec::new(),
    })
}

/// The next-request diagnostic for an unreadable branch projection.
///
/// It carries no refs on purpose: nothing was read, so nothing can be marked read, and the
/// model must not be told an empty lane is the fact. The block is repeated until a read
/// succeeds, which is what keeps the failure from going permanently silent.
fn unavailable_adoption(reason: &str) -> ChildAdoption {
    ChildAdoption {
        text: format!(
            "{UNAVAILABLE_BLOCK_HEADING}\n\nThe branch projection could not be read ({reason}). \
             No background-process terminal or task message is reported by this block for now; \
             nothing was marked read, and the next request tries again."
        ),
        refs: Vec::new(),
    }
}

/// The guidance this task run has not been shown yet, filtered by run generation.
fn guidance_adoption(
    state: &TaskMessageBranch,
    task_id: &str,
    run_generation: u64,
    budget: &mut PageBudget,
) -> Option<ChildAdoption> {
    let facts: Vec<&GuidanceFact> = state
        .guidance
        .iter()
        .filter(|fact| {
            !fact.accepted
                && !state.consumed.contains(&fact.receipt)
                && fact.task_id == task_id
                && fact.run_generation == run_generation
        })
        .collect();
    if facts.is_empty() {
        return None;
    }
    // The same paged renderer the parent's message lane uses: one budget, elided bodies with
    // their record named, and the first fact always shown.
    let page = crate::task_messages::render_message_page(
        &TaskMessageBranch {
            guidance: facts.iter().map(|fact| (*fact).clone()).collect(),
            responses: Vec::new(),
            consumed: state.consumed.clone(),
        },
        budget,
    );
    page
}

fn exec_summary(fact: &ExecReceiptFact) -> String {
    let exit = fact
        .exit_code
        .map(|code| format!(", exit code {code}"))
        .unwrap_or_default();
    let reason = fact
        .stop_reason
        .as_deref()
        .map(|reason| format!(", {reason}"))
        .unwrap_or_default();
    format!("{} {}{exit}{reason}", fact.program, fact.status)
}

fn exec_references(fact: &ExecReceiptFact) -> Vec<String> {
    let mut refs = Vec::new();
    if let Some(blob) = &fact.stdout_ref {
        refs.push(format!("stdout:{}", blob.blob_id));
    }
    if let Some(blob) = &fact.stderr_ref {
        refs.push(format!("stderr:{}", blob.blob_id));
    }
    refs
}

fn exec_item(
    fact: &ExecReceiptFact,
    consumed: &std::collections::BTreeSet<String>,
) -> AsyncWaitReadiness {
    AsyncWaitReadiness::Item(AsyncWaitItem {
        kind: AsyncInputKind::Exec,
        task_id: fact.task_id.clone(),
        status: fact.status.clone(),
        receipt: (!exec_fact_consumed(fact, consumed)).then(|| fact.receipt.clone()),
        summary: exec_summary(fact),
        references: exec_references(fact),
    })
}

fn exec_terminal_check(
    fact: &ExecReceiptFact,
    consumed: &std::collections::BTreeSet<String>,
) -> Check {
    if fact.status == "cancelled" {
        return Check::Wait;
    }
    Check::Ready(exec_item(fact, consumed))
}

fn render_log(label: &str, blob: &Option<pet_kernel::BlobRef>) -> String {
    match blob {
        Some(blob) => format!(
            "{label} log blob `{}` ({} bytes, {})",
            blob.blob_id,
            blob.total_bytes,
            if blob.reachable && blob.durability == "fsynced" {
                "fsynced"
            } else {
                "not confirmed durable"
            }
        ),
        None => format!("{label}: no log reference"),
    }
}

fn render_exec_fact(fact: &ExecReceiptFact) -> String {
    let exit = fact
        .exit_code
        .map(|code| format!(", exit code {code}"))
        .unwrap_or_default();
    let reason = fact
        .stop_reason
        .as_deref()
        .map(str::trim)
        .filter(|reason| !reason.is_empty())
        .map(|reason| format!("; stopReason: {reason}"))
        .unwrap_or_default();
    let stdout = render_log("stdout", &fact.stdout_ref);
    let stderr = render_log("stderr", &fact.stderr_ref);
    let has_logs = fact.stdout_ref.is_some() || fact.stderr_ref.is_some();
    let guidance = if has_logs {
        format!(
            "read the log with `blob.read`; `exec.list` with `{}` shows the current view",
            fact.task_id
        )
    } else if fact.orphaned {
        "inherited orphan: it cannot be resumed or waited on from this branch, and the current \
         process registry may have no record of it"
            .to_string()
    } else {
        format!(
            "no output log reference; `exec.list` with `{}` shows the current view",
            fact.task_id
        )
    };
    format!(
        "- `{}` (exec, {}: {}{}{}; {}; {}). {}",
        fact.task_id, fact.status, fact.program, exit, reason, stdout, stderr, guidance
    )
}

fn steering_key(identity: &Identity) -> SteeringKey {
    SteeringKey {
        profile: identity.profile_id.clone(),
        session: identity.session_id.clone(),
        branch: identity.branch_id.clone(),
        turn: identity.turn_id.clone().unwrap_or_default(),
    }
}

/// Drops the drained epochs of **other** turns in this one scope.
///
/// The map exists so a late observer notification cannot resurrect an input the loop already
/// adopted (its generation is remembered as drained). That fact is only needed while the turn
/// that owns it can still be observed — the observer is registered per turn and the queue is
/// per turn — so a finished turn's fully drained epoch is dead weight. Keeping them is what made
/// the map grow with the number of turns a conversation served.
///
/// An epoch with `arrived > drained` is never pruned, whatever its turn: that is a real input
/// nobody has adopted yet, and losing it would lose the user's correction. Pruning a drained
/// epoch loses nothing either — a genuinely new arrival recreates it.
fn prune_drained_turns(steering: &mut HashMap<SteeringKey, SteeringEpoch>, current: &SteeringKey) {
    steering.retain(|key, epoch| {
        key == current
            || key.profile != current.profile
            || key.session != current.session
            || key.branch != current.branch
            || epoch.arrived > epoch.drained
    });
}

fn wait_key(identity: &Identity) -> String {
    format!(
        "{}\0{}\0{}",
        identity.profile_id, identity.session_id, identity.branch_id
    )
}

impl ChildResultSource for AsyncInputs {
    fn progress_coordinates(&self, scope: &ChildTurnScope) -> Option<String> {
        self.task_results.progress_coordinates(scope)
    }

    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        // One budget for one request, spent in this order: what a child finished (the work the
        // parent delegated), what the background processes did, then the messages that were
        // sent. The user's own message is not in this account at all — the loop charges this
        // block beside the conversation — so a busy session cannot crowd the user out here.
        //
        // The whole block is read under one visibility coordinate: if the coordinate read
        // before the reads differs from the one read after them, the combination never existed
        // at one instant and the block is recomputed instead of being served or cached.
        loop {
            let visibility = match self
                .store
                .branch_visibility(&scope.session_id, &scope.branch_id)
            {
                Ok(visibility) => visibility,
                Err(error) => {
                    let mut budget = PageBudget::new(
                        self.adoption_budget.saturating_sub(page_overhead_tokens()),
                    );
                    let tasks = self.task_results.adopted_within(scope, &mut budget);
                    let adoption = combine_adoptions([
                        tasks,
                        Some(unavailable_adoption(&format!(
                            "the branch visibility could not be read: {error}"
                        ))),
                    ]);
                    return adoption.map(|mut adoption| {
                        adoption.text.push_str(&deferred_note(budget.deferred()));
                        adoption
                    });
                }
            };
            let accepted = self.accepted.load(Ordering::SeqCst);
            let mut budget =
                PageBudget::new(self.adoption_budget.saturating_sub(page_overhead_tokens()));
            let budget_before = budget;
            let cached_turn = !scope.turn_id.trim().is_empty();
            let task_read = cached_turn
                .then(|| self.task_adoption_read(&visibility, scope, accepted, &mut budget));
            let tasks = match &task_read {
                Some(TaskAdoptionRead::Hit(adoption)) => adoption.clone(),
                Some(TaskAdoptionRead::Computed { adoption, .. }) => adoption.clone(),
                None => self.task_results.adopted_within(scope, &mut budget),
            };
            let branch = self
                .projection
                .load_at(&visibility, &scope.session_id, &scope.branch_id);
            if matches!(&branch, Ok(None)) {
                continue;
            }
            let after = match self
                .store
                .branch_visibility(&scope.session_id, &scope.branch_id)
            {
                Ok(after) => after,
                Err(error) => {
                    let adoption = combine_adoptions([
                        tasks,
                        Some(unavailable_adoption(&format!(
                            "the branch visibility could not be re-read: {error}"
                        ))),
                    ]);
                    return adoption.map(|mut adoption| {
                        adoption.text.push_str(&deferred_note(budget.deferred()));
                        adoption
                    });
                }
            };
            if after != visibility || self.accepted.load(Ordering::SeqCst) != accepted {
                continue;
            }
            let tasks = match task_read {
                Some(TaskAdoptionRead::Computed {
                    generation,
                    accepted,
                    adoption,
                    deferred,
                }) => {
                    let key = (scope.session_id.clone(), scope.branch_id.clone());
                    match self.commit_task_adoption(
                        key,
                        visibility,
                        generation,
                        accepted,
                        adoption,
                        deferred,
                        budget_before,
                        &mut budget,
                    ) {
                        Ok(tasks) => tasks,
                        Err(()) => continue,
                    }
                }
                _ => tasks,
            };
            let adoption = match branch {
                Ok(Some(lanes)) => combine_adoptions([
                    tasks,
                    exec_adoption_within(&lanes.exec, &mut budget),
                    render_message_page(&lanes.messages, &mut budget),
                ]),
                Ok(None) => continue,
                Err(error) => combine_adoptions([tasks, Some(unavailable_adoption(&error))]),
            };
            return adoption.map(|mut adoption| {
                adoption.text.push_str(&deferred_note(budget.deferred()));
                adoption
            });
        }
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        let parts = partition_receipts(refs);
        if !parts.task_refs.is_empty() {
            // An acceptance is a write to the result index, not a new branch event: the
            // watermark does not move, so the cached adoption is invalidated here.
            self.accepted.fetch_add(1, Ordering::SeqCst);
            self.task_results.accepted(scope, &parts.task_refs);
        }
        if !parts.exec_keys.is_empty() {
            accept_exec_receipts(
                &self.store,
                self.published.as_ref(),
                scope,
                &parts.exec_keys,
            );
        }
        for receipt in &parts.message_refs {
            if let Err(error) =
                accept_scope_receipt(&self.store, scope, receipt, self.published.clone())
            {
                eprintln!(
                    "pet-harness: task message receipt {receipt} acceptance was not recorded: {error}"
                );
            }
        }
    }

    fn still_running(&self, scope: &ChildTurnScope) -> u64 {
        // The count the closing wait polls reads the flag and the state only: the join rule
        // stays with the delivery predicate the ledger owns, so this is the same set without
        // every row's brief, model binding and snapshot.
        if scope.turn_id.trim().is_empty() {
            return 0;
        }
        let Ok(states) = self.store.task_join_states(&scope.turn_id) else {
            // A read that failed is not the fact "no child is running"; report it as unknown so
            // the closing wait cannot mistake it for ChildrenClosed.
            return UNAVAILABLE_RUNNING;
        };
        states
            .into_iter()
            .filter(|(detached, state)| {
                crate::tasks::service::delivery::must_join_before_delivery(*detached, state)
            })
            .count() as u64
    }

    fn pending_children(&self, scope: &ChildTurnScope) -> Vec<ChildPending> {
        self.task_results.pending_children(scope)
    }
}

/// The child runner's own projection: guidance for its task run, plus the exec terminals on
/// its branch.
///
/// A child starts background processes on its **own** branch, and its terminal facts live in
/// the same branch log the parent projection reads. Without this source the child's request
/// carries no exec adoption and no acceptance is ever recorded for `exec:` receipts, so a
/// `wait(any)` in the child returns the same finished process on every call. The guidance half
/// keeps the task/generation filter the previous `GuidanceSource` binding had.
///
/// The child branch's other message lane is guidance itself (a `task.respond` is written on the
/// **parent** branch), which is why only guidance is rendered here: rendering the whole message
/// lane would repeat guidance and leak another run generation's messages into a resumed run.
impl ChildResultSource for ChildAsyncInputs {
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        // The child's own page: guidance for its run generation first (instruction), then the
        // exec terminals it started itself. Like the parent projection, it is read under one
        // verified visibility coordinate so both halves describe the same instant.
        loop {
            let mut budget =
                PageBudget::new(ASYNC_ADOPTION_TOKEN_BUDGET.saturating_sub(page_overhead_tokens()));
            let visibility = match self
                .store
                .branch_visibility(&scope.session_id, &scope.branch_id)
            {
                Ok(visibility) => visibility,
                Err(error) => {
                    return Some(unavailable_adoption(&format!(
                        "the branch visibility could not be read: {error}"
                    )))
                }
            };
            let lanes = self
                .projection
                .load_at(&visibility, &scope.session_id, &scope.branch_id);
            if matches!(&lanes, Ok(None)) {
                continue;
            }
            let after = match self
                .store
                .branch_visibility(&scope.session_id, &scope.branch_id)
            {
                Ok(after) => after,
                Err(error) => {
                    return Some(unavailable_adoption(&format!(
                        "the branch visibility could not be re-read: {error}"
                    )))
                }
            };
            if after != visibility {
                continue;
            }
            let adoption = match lanes {
                Ok(Some(lanes)) => combine_adoptions([
                    guidance_adoption(
                        &lanes.messages,
                        &self.task_id,
                        self.run_generation,
                        &mut budget,
                    ),
                    exec_adoption_within(&lanes.exec, &mut budget),
                ]),
                Ok(None) => continue,
                Err(error) => Some(unavailable_adoption(&error)),
            };
            return adoption.map(|mut adoption| {
                adoption.text.push_str(&deferred_note(budget.deferred()));
                adoption
            });
        }
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        let parts = partition_receipts(refs);
        if !parts.exec_keys.is_empty() {
            accept_exec_receipts(
                &self.store,
                self.published.as_ref(),
                scope,
                &parts.exec_keys,
            );
        }
        for receipt in &parts.message_refs {
            if let Err(error) =
                accept_scope_receipt(&self.store, scope, receipt, self.published.clone())
            {
                eprintln!(
                    "pet-harness: task message receipt {receipt} acceptance was not recorded: {error}"
                );
            }
        }
        // A child is offered no `task.spawn`, so a bare task receipt cannot name one of its
        // children; dropping it keeps the parent's result ledger untouched.
    }

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        0
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        Vec::new()
    }
}

impl AsyncInputSource for AsyncInputs {
    fn pending(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        ChildResultSource::adopted_for_turn(self, scope)
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        ChildResultSource::accepted(self, scope, refs)
    }

    fn steering_arrived(&self, identity: &Identity) {
        self.record_steering_arrival(identity, None);
    }

    fn steering_arrived_at(&self, identity: &Identity, generation: u64) {
        self.record_steering_arrival(identity, Some(generation));
    }

    fn steering_drained(&self, identity: &Identity) {
        self.record_steering_drained(identity, None);
    }

    fn steering_drained_at(&self, identity: &Identity, generation: u64) {
        self.record_steering_drained(identity, Some(generation));
    }

    fn wait(
        &self,
        identity: &Identity,
        selector: AsyncWaitSelector,
        timeout: Duration,
        cancel: CancelToken,
    ) -> BoxFut<'_, AsyncWaitReadiness> {
        let identity = identity.clone();
        Box::pin(async move {
            let key = wait_key(&identity);
            {
                let mut waiting = self.waiting.lock().expect("wait state");
                if !waiting.insert(key.clone()) {
                    return AsyncWaitReadiness::AlreadyWaiting;
                }
            }
            let _guard = WaitGuard { inputs: self, key };
            let deadline = tokio::time::Instant::now() + timeout;
            let progress_only = matches!(&selector, AsyncWaitSelector::Progress);
            let mut saw_running = false;
            // The coordinate the last full read was made at. One notification reaches every
            // waiter in the process, so the wake itself says nothing about *this* scope: the
            // cheap coordinate is what decides whether a read is owed. An unrelated child's
            // event therefore wakes this wait without making it read this branch's ledger.
            let mut checked_at: Option<BranchVisibility> = None;
            let mut woke = false;
            loop {
                let notified = self.changed.notified();
                tokio::pin!(notified);
                if cancel.is_cancelled() {
                    return AsyncWaitReadiness::Interrupted;
                }
                if self.take_steering(&identity) {
                    return AsyncWaitReadiness::UserSteer;
                }
                if !progress_only {
                    let visibility = match self
                        .store
                        .branch_visibility(&identity.session_id, &identity.branch_id)
                    {
                        Ok(visibility) => visibility,
                        Err(error) => {
                            return unavailable_item(format!(
                                "the branch visibility could not be read: {error}"
                            ))
                        }
                    };
                    if checked_at.as_ref() != Some(&visibility) {
                        let (check, used) = self.check_at(&identity, &selector, &mut saw_running);
                        if let Some(used) = used {
                            checked_at = Some(used);
                        }
                        match check {
                            Check::Ready(readiness) => return readiness,
                            Check::Wait => {}
                        }
                    }
                }
                if woke {
                    self.rechecks.fetch_add(1, Ordering::SeqCst);
                }
                if tokio::time::Instant::now() >= deadline {
                    return AsyncWaitReadiness::Timeout;
                }
                self.wait_ready.fetch_add(1, Ordering::SeqCst);
                tokio::select! {
                    _ = &mut notified => {
                        woke = true;
                        if progress_only {
                            return AsyncWaitReadiness::Progress;
                        }
                    }
                    _ = tokio::time::sleep_until(deadline) => {
                        return AsyncWaitReadiness::Timeout;
                    }
                    _ = cancel.cancelled() => {
                        return AsyncWaitReadiness::Interrupted;
                    }
                }
            }
        })
    }
}
