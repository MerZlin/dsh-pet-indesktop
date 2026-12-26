//! A child whose caller stated no wall clock or tool time must keep running while it makes
//! progress, instead of inheriting an arbitrary ten-minute / thirty-minute / five-minute total.
//!
//! These cases are deterministic: the runtime is paused and the only clock that moves is tokio's
//! virtual one, so "ran for 2 000 seconds" costs no real waiting. Each case pins one half of the
//! rule that the service and the loop must agree on:
//!
//! 1. **Unstated** wall clock / tool time: a child that keeps doing steps past the old 600 s and
//!    1 800 s boundaries still finishes `committed`.
//! 2. **Explicit short** wall clock still ends the child (`failed`, with the granted number).
//! 3. **Explicit 1 800 000 ms** still ends the child, exactly as a stated budget must.
//! 4. **A parent Stop** is still a cancel, not a deadline.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use pet_harness::tasks::{
    child_loop_config, ChildLimits, ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope,
    ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskService, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_loop::LoopConfig;

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-child-long-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("workspace");
    dir
}

fn scope(turn: &str, workspace: &std::path::Path) -> ParentScope {
    ParentScope::turn(turn, "session:parent", workspace, 12)
}

fn request(task: &str, budget: TaskBudget, deadline_ms: Option<u64>) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: Vec::new(),
        budget,
        deadline_ms,
        role_id: None,
        detach: false,
        origin: Default::default(),
    }
}

async fn wait_until(mut condition: impl FnMut() -> bool, label: &str) {
    // A short poll would keep the paused clock at 1 ms: auto-advance jumps to the **earliest**
    // pending timer, and the poll itself would always be the earliest. A one-second poll lets
    // the child's own (much longer) timers win, which is the whole point of this file.
    for _ in 0..10_000 {
        if condition() {
            return;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    panic!("timed out waiting for {label}");
}

async fn settled(service: &Arc<TaskService>, task_id: &str) -> pet_harness::tasks::ChildState {
    wait_until(
        || {
            service
                .child(task_id)
                .map(|child| child.phase.is_terminal())
                .unwrap_or(false)
        },
        &format!("{task_id} to settle"),
    )
    .await;
    service.child(task_id).expect("the child exists")
}

/// A child that does real steps, one every `step`; each completed step is progress.
struct StepRunner {
    step: Duration,
    steps: usize,
    started: Arc<AtomicUsize>,
    done: Arc<AtomicUsize>,
}

impl ChildRunner for StepRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            self.started.fetch_add(1, Ordering::SeqCst);
            for _ in 0..self.steps {
                tokio::time::sleep(self.step).await;
                self.done.fetch_add(1, Ordering::SeqCst);
            }
            let mut outcome = ChildRunOutcome::failed("");
            outcome.kind = ResultKind::Committed;
            outcome.summary = "finished every step".to_string();
            outcome
        })
    }
}

/// A child that only stops when its token is cancelled. Used to observe the deadline/Stop.
struct WaitingRunner {
    started: Arc<AtomicUsize>,
}

impl ChildRunner for WaitingRunner {
    fn run(&self, _ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            self.started.fetch_add(1, Ordering::SeqCst);
            cancel.cancelled().await;
            ChildRunOutcome::cancelled("stopped by its token")
        })
    }
}

// ---------------------------------------------------------------------------
// 1. unstated budgets keep the child alive past the old default boundaries
// ---------------------------------------------------------------------------

#[tokio::test(start_paused = true)]
async fn unstated_budgets_keep_running_past_the_old_600s_and_1800s_wall_clocks() {
    let root = temp_dir("unstated-long");
    let workspace = root.join("workspace");
    let started = Arc::new(AtomicUsize::new(0));
    let done = Arc::new(AtomicUsize::new(0));
    let runner = Arc::new(StepRunner {
        step: Duration::from_secs(500),
        steps: 5,
        started: Arc::clone(&started),
        done: Arc::clone(&done),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:long", &workspace);
    let began = tokio::time::Instant::now();

    let receipt = service
        .spawn(
            &scope,
            request("keep working", TaskBudget::requests(4), None),
        )
        .await
        .expect("spawned");

    let child = settled(&service, &receipt.task_id).await;
    let elapsed = began.elapsed();
    assert!(
        elapsed >= Duration::from_secs(1_800),
        "the child worked for {elapsed:?}; it must not be cut by the old 600 s / 1 800 s defaults"
    );
    assert_eq!(
        done.load(Ordering::SeqCst),
        5,
        "every step ran: a default total wall clock would have stopped it mid-way"
    );
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Committed,
        "progress over more than 1 800 s is still a success: {result:?}"
    );
    assert_eq!(
        receipt.wall_clock_ms, 0,
        "an unstated wall clock is not a number to enforce"
    );
    assert_eq!(
        receipt.tool_time_ms, 0,
        "an unstated tool time is not a number to enforce"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. an explicit short wall clock still ends the child
// ---------------------------------------------------------------------------

#[tokio::test(start_paused = true)]
async fn an_explicit_short_wall_clock_still_ends_the_child() {
    let root = temp_dir("explicit-short");
    let workspace = root.join("workspace");
    let started = Arc::new(AtomicUsize::new(0));
    let runner = Arc::new(WaitingRunner {
        started: Arc::clone(&started),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:short", &workspace);

    let receipt = service
        .spawn(
            &scope,
            request(
                "wait",
                TaskBudget::requests(2).with_wall_clock_ms(5_000),
                None,
            ),
        )
        .await
        .expect("spawned");
    assert_eq!(receipt.wall_clock_ms, 5_000);
    wait_until(|| started.load(Ordering::SeqCst) == 1, "the child to start").await;

    tokio::time::advance(Duration::from_millis(5_001)).await;
    let child = settled(&service, &receipt.task_id).await;
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Failed,
        "an explicitly stated deadline must still stop the child: {result:?}"
    );
    assert!(
        result.summary.contains("5000 ms"),
        "the result names the granted number: {}",
        result.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. an explicit 1 800 000 ms wall clock still ends the child
// ---------------------------------------------------------------------------

#[tokio::test(start_paused = true)]
async fn an_explicit_thirty_minute_wall_clock_still_ends_the_child() {
    let root = temp_dir("explicit-max");
    let workspace = root.join("workspace");
    let started = Arc::new(AtomicUsize::new(0));
    let runner = Arc::new(WaitingRunner {
        started: Arc::clone(&started),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:max", &workspace);

    let receipt = service
        .spawn(
            &scope,
            request(
                "wait",
                TaskBudget::requests(2).with_wall_clock_ms(1_800_000),
                None,
            ),
        )
        .await
        .expect("spawned");
    assert_eq!(receipt.wall_clock_ms, 1_800_000);
    wait_until(|| started.load(Ordering::SeqCst) == 1, "the child to start").await;

    tokio::time::advance(Duration::from_millis(1_800_001)).await;
    let child = settled(&service, &receipt.task_id).await;
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Failed,
        "a stated 30-minute budget must still stop the child: {result:?}"
    );
    assert!(
        result.summary.contains("1800000 ms"),
        "the result names the granted number: {}",
        result.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. a parent Stop is still a cancel
// ---------------------------------------------------------------------------

#[tokio::test(start_paused = true)]
async fn a_parent_stop_still_cancels_a_child_with_no_stated_wall_clock() {
    let root = temp_dir("parent-stop");
    let workspace = root.join("workspace");
    let started = Arc::new(AtomicUsize::new(0));
    let runner = Arc::new(WaitingRunner {
        started: Arc::clone(&started),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:stop", &workspace);

    let receipt = service
        .spawn(&scope, request("wait", TaskBudget::requests(2), None))
        .await
        .expect("spawned");
    wait_until(|| started.load(Ordering::SeqCst) == 1, "the child to start").await;

    let report = service.cancel_parent("turn:stop").await;
    assert_eq!(
        (report.settled, report.results_drained),
        (1, 1),
        "{report:?}"
    );
    let child = service.child(&receipt.task_id).expect("the child exists");
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Cancelled,
        "the user's Stop is a cancel, never an invented deadline: {result:?}"
    );
    assert!(
        !result.summary.contains("wall-clock deadline"),
        "and no limit is claimed to have run out: {}",
        result.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// the resolver: unstated != "the old default"
// ---------------------------------------------------------------------------

#[test]
fn unstated_time_budgets_resolve_to_no_total_bound() {
    let limits = ChildLimits::resolve(&TaskBudget::default(), None);
    assert_eq!(
        limits.wall_clock_ms, 0,
        "an unstated wall clock is not a 10-minute total"
    );
    assert_eq!(
        limits.tool_time_ms(),
        0,
        "an unstated tool time is not a 5-minute total"
    );

    // An explicit request keeps the documented floor and is otherwise executed as stated:
    // there is no silent upper clamp to a legacy 30 minutes.
    let short = TaskBudget::requests(1).with_wall_clock_ms(1);
    assert_eq!(
        ChildLimits::resolve(&short, None).wall_clock_ms,
        1_000,
        "explicit values keep the one-second floor"
    );
    let max = TaskBudget::requests(1).with_wall_clock_ms(1_800_000);
    assert_eq!(
        ChildLimits::resolve(&max, None).wall_clock_ms,
        1_800_000,
        "an explicit 30 minutes is still exactly 30 minutes"
    );
    let long = TaskBudget::requests(1).with_wall_clock_ms(7_200_000);
    assert_eq!(
        ChildLimits::resolve(&long, None).wall_clock_ms,
        7_200_000,
        "an explicit two hours is two hours, not a truncated thirty minutes"
    );
    let huge = TaskBudget::requests(1).with_wall_clock_ms(u64::MAX);
    assert_eq!(
        ChildLimits::resolve(&huge, None).wall_clock_ms,
        u64::MAX,
        "there is no upper clamp: the stated number is the bound"
    );

    // A host deadline is itself an explicit bound even when the ask stated none.
    let host = ChildLimits::resolve(&TaskBudget::default(), Some(5_000));
    assert_eq!(host.wall_clock_ms, 5_000);

    // An explicit tool total still never exceeds an explicit wall clock.
    let narrow = TaskBudget::requests(1)
        .with_wall_clock_ms(3_000)
        .with_tool_seconds(600);
    assert_eq!(
        ChildLimits::resolve(&narrow, None).tool_time_ms(),
        3_000,
        "an explicit tool total is still capped by the explicit wall clock"
    );
}

/// The loop must agree with the service about whether a total exists. A parent with no stated
/// wall clock (`resource_budget`/`turn_checkpoints` off) is exactly the case that used to make
/// the loop enforce its own 30-minute default on an unstated child.
#[test]
fn the_child_loop_does_not_invent_a_total_wall_clock() {
    let parent = LoopConfig::default();
    let unstated = ChildLimits::resolve(&TaskBudget::default(), None);
    let config = child_loop_config(&parent, &unstated);
    assert_eq!(
        config.wall_clock_limit_ms(),
        None,
        "an unstated child has no total wall clock in the loop either"
    );
    assert!(
        config.resource_budget,
        "the existing progress-budget switch is what removes the loop's default total"
    );

    // An explicit child bound is still enforced by the loop, at the granted number.
    let explicit = ChildLimits::resolve(&TaskBudget::requests(1).with_wall_clock_ms(5_000), None);
    let config = child_loop_config(&parent, &explicit);
    assert_eq!(config.wall_clock_limit_ms(), Some(5_000));

    // A parent wall clock the user did state still owns an unstated child: it is not a default.
    let mut stated_parent = LoopConfig::default();
    stated_parent.budget.max_wall_clock_ms = 7_000;
    stated_parent.wall_clock_explicit = true;
    let config = child_loop_config(&stated_parent, &unstated);
    assert_eq!(
        config.wall_clock_limit_ms(),
        Some(7_000),
        "the child may not outlive a budget the user stated for its parent turn"
    );
}

// ---------------------------------------------------------------------------
// 5. a stated parent wall clock is the child's real bound, and every surface says so
// ---------------------------------------------------------------------------

/// The resolver takes the owning turn's effective total as a third cap: an unstated child of
/// a bounded turn is **not** unbounded, and the tighter of ask / host deadline / parent wins.
#[test]
fn a_stated_parent_bound_is_part_of_the_childs_limits() {
    let inherited = ChildLimits::resolve_with_parent(&TaskBudget::default(), None, Some(7_000));
    assert_eq!(inherited.wall_clock_ms, 7_000);
    assert!(
        !inherited.wall_clock_is_unlimited(),
        "a child of a bounded turn is not unbounded"
    );

    // The child's own ask is still a cap, and the tighter number wins.
    let ask_larger = TaskBudget::requests(1).with_wall_clock_ms(30_000);
    assert_eq!(
        ChildLimits::resolve_with_parent(&ask_larger, None, Some(7_000)).wall_clock_ms,
        7_000
    );
    let ask_smaller = TaskBudget::requests(1).with_wall_clock_ms(3_000);
    assert_eq!(
        ChildLimits::resolve_with_parent(&ask_smaller, None, Some(7_000)).wall_clock_ms,
        3_000
    );

    // The child is told the number that will really stop it.
    let ctx = ChildRunContext {
        task_id: "task:1".to_string(),
        parent_turn_id: "turn:t".to_string(),
        child_session_id: "session:c".to_string(),
        child_branch_id: "branch:c".to_string(),
        role_id: None,
        instruction: "look".to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        workspace_root: std::path::PathBuf::from("."),
        allowed_paths: Vec::new(),
        evaluator_materials: None,
        granted_requests: 2,
        limits: inherited.clone(),
        brief: None,
        base_digest: String::new(),
        base: std::sync::Arc::new(std::collections::BTreeMap::new()),
        pool: std::sync::Arc::new(std::sync::Mutex::new(pet_harness::tasks::BudgetPool::new(
            "turn:t", 4,
        ))),
        processes: std::sync::Arc::new(pet_harness::tasks::ProcessRegistry::new()),
        run_index: 0,
        run_generation: 1,
        task_service: None,
    };
    let section = pet_harness::tasks::child_system_section(&ctx);
    assert!(
        section.contains("7 s of wall clock") && !section.contains("no fixed wall-clock limit"),
        "the child must be told the inherited bound, not 'unlimited': {section}"
    );
}

#[tokio::test(start_paused = true)]
async fn a_stated_parent_wall_clock_reaches_the_receipt_view_and_the_deadline() {
    let root = temp_dir("inherited-wall");
    let workspace = root.join("workspace");
    let started = Arc::new(AtomicUsize::new(0));
    let runner = Arc::new(WaitingRunner {
        started: Arc::clone(&started),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    // The turn is bounded by a number somebody stated (7 s), and it tells the service what its
    // own loop is bounded by. `ParentScope::turn` uses `Exact`, so state the same bound here.
    let mut scope = scope("turn:inherit", &workspace);
    scope.request_bound = pet_harness::tasks::RequestBound::Work(12);
    service
        .begin_turn_with_wall_clock("turn:inherit", &workspace, Some(12), Some(7_000))
        .expect("the turn starts");

    let receipt = service
        .spawn(&scope, request("wait", TaskBudget::requests(2), None))
        .await
        .expect("spawned");
    assert_eq!(
        receipt.wall_clock_ms, 7_000,
        "the receipt states the turn's stated bound, not 0"
    );
    assert!(
        !receipt.wall_clock_unlimited,
        "a bounded turn does not hand its child an unlimited receipt"
    );

    let view = service.child_view(&receipt.task_id).expect("the child");
    assert_eq!(view["wallClockMs"], serde_json::json!(7_000));
    assert_eq!(view["wallClockUnlimited"], serde_json::json!(false));
    // `taskReadResult` requires both; the live answer and the durable one are one shape.
    assert!(
        view.get("role").is_some(),
        "the live read carries the role snapshot: {view}"
    );
    assert!(
        view.get("identity").is_some(),
        "the live read carries the identity snapshot: {view}"
    );
    let tree = service.tree("turn:inherit");
    assert_eq!(tree["children"][0]["wallClockMs"], serde_json::json!(7_000));
    assert_eq!(
        tree["children"][0]["wallClockUnlimited"],
        serde_json::json!(false)
    );

    wait_until(|| started.load(Ordering::SeqCst) == 1, "the child to start").await;
    tokio::time::advance(Duration::from_millis(7_001)).await;
    let child = settled(&service, &receipt.task_id).await;
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Failed,
        "the inherited bound is enforced, not just reported: {result:?}"
    );
    assert!(
        result.summary.contains("7000 ms"),
        "the failure names the inherited number: {}",
        result.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 6. a resumed run gets a fresh clock, not the previous run's trip
// ---------------------------------------------------------------------------

#[test]
fn a_resumed_run_starts_the_tool_clock_fresh_and_keeps_the_log() {
    use pet_harness::tasks::{ToolCallRecord, ToolClock};

    let log = ToolCallRecord {
        tool: "fs.read".to_string(),
        target_kind: "file".to_string(),
        target: "a.txt".to_string(),
        outcome: "succeeded".to_string(),
        error_class: None,
        duration_ms: 12,
    };

    // A gated clock that ran out inside one call: the next run must not inherit the trip.
    let gated = ToolClock::new_progress_gated(1_000);
    gated.charge(Duration::from_millis(1_000));
    gated.trip("slow.tool");
    assert!(gated.record(log.clone()));
    assert_eq!(gated.remaining(), Duration::ZERO);
    gated.begin_run();
    assert_eq!(
        gated.remaining(),
        Duration::from_millis(1_000),
        "the new run gets the full no-progress bound"
    );
    assert!(
        !gated.tripped(),
        "the previous run's trip is not this run's"
    );
    assert!(gated.tripped_tool().is_none());
    assert_eq!(
        gated.calls().len(),
        1,
        "the call log is history and survives"
    );

    // A cumulative allowance is per run too; the pool's request spend is not reset here.
    let total = ToolClock::new(5_000);
    total.charge(Duration::from_millis(4_500));
    total.begin_run();
    assert_eq!(total.remaining(), Duration::from_millis(5_000));
    assert_eq!(total.spent_ms(), 0);
}
