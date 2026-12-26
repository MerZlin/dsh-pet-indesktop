from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from . import actions, model, timeline
from .harness_receipts import MAX_PENDING, publication
from .receipt_capacity import (
    ReceiptCapacity,
    available_only,
    legacy_capacity,
    legacy_of,
    merge_reported,
    owners_of,
    unattributed_of,
    with_full,
)

_ONE_SHOT = (timeline.KIND_AT, timeline.KIND_AFTER)
_TERMINAL = (model.STATE_CANCELLED, model.STATE_FINISHED)

#: 退出/停用路径上等一次在飞结算落盘的上限（GUI 线程上的**有界**等待，只在这一拍）。
QUIESCE_TIMEOUT_S = 0.25
#: 结算结论最多留几份（接收方不在了就不该无限攒）。
MAX_RESULTS = 64

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CancelSource:
    session_id: str
    branch_id: str
    turn_id: str
    operation_id: str
    delivery_proof: str = ""


@dataclass(frozen=True, slots=True)
class Settlement:
    """一次投递收口的**纯数据**描述：worker 线程只认这个，不认服务/控件。"""

    generation: int
    ids: tuple[str, ...] = ()          # accepted / replayed：可以 ack
    retired: tuple[str, ...] = ()      # 需要先把缺口落盘，之后才允许 ack
    reported: tuple[dict, ...] = ()    # 引擎回报"回执存储已满"的归属
    available: tuple[dict, ...] = ()   # 已证明容量恢复的归属
    client: object = None              # 投递来源（回踢用；普通对象）
    migrate: bool = False              # 独立的投递前事务，不能提前消耗归属证据


@dataclass(frozen=True, slots=True)
class SettlementResult:
    """一次结算的落盘结论（回到 GUI 线程，只用来应用**已经落盘**的事实）。"""

    generation: int
    client: object = None
    task_ids: tuple[str, ...] = ()     # 任务定义里已经去掉的 id
    state_ids: tuple[str, ...] = ()    # 运行态里已经去掉的 id
    record: tuple | None = None        # (owners, unattributed)：已记下的"满"
    gap: bool = False                  # 缺口确实落盘了
    clear: tuple | None = None         # (owners, unattributed)：已恢复的容量
    available: tuple[dict, ...] = ()
    failed: bool = False
    settlement_id: int = 0             # 这一次结算在落盘清单里的编号（释放未 apply 的叠加事实）
    migrated: bool = False             # 迁移已持久化，可以开始投递


def cancellation_version(task):
    return {key: value for key, value in task.items() if key != "receipt_outbox"} if task is not None else None


def _global_owner(task) -> bool:
    """任务的所有者是 `scope=global`：它**按设计**在宿主回执协议之外。

    宿主只为 workspace 作用域的 operation 发 receipt token（`host_operations._propose`
    的同一判据），所以全局提醒没有 `host_receipt_token` 是合法形状，不是缺口。判据读
    `host_owner["scope"]`——所有权比较（`host_operations._owned`）用的就是这一份作用域，
    这里不另造一个来源；认错的代价不对称，所以只有所有者**确实**是 global 才放行，
    owner 缺失或形状不可辨认一律照旧 fail-visible。
    """
    owner = task.get("host_owner")
    return isinstance(owner, dict) and owner.get("scope") == "global"


def _settle(store, settlement, mark_committed, *, token=0, mark_gap=None,
            mark_full=None) -> SettlementResult:
    """在**盘上的基础快照**上结算一次（调用方已经持有 `store.write_transaction()`）。

    步骤与旧实现逐条对齐：`record` → `mark_gap` → `ack`（先任务定义、后运行态）→
    `clear`。差别只有一个：写的是"基础快照 + 这条差值"，不是 GUI 的内存快照，所以
    并发的那次 GUI 写不会被覆盖回去。每成功写一步就把 ack id / 缺口 / 容量事实记进
    回调——**还在事务里**；GUI 的快照合并也走同一把写锁，因此只能看到这些差值的
    最终形态，不会出现"盘上已经 ack、GUI 又写回去"的窗口。
    """
    task_ids: list[str] = []
    state_ids: list[str] = []
    record = None
    cleared = None
    gap = False
    failed = False

    state_doc = store.peek_state()
    tasks_doc = store.load_tasks()
    if state_doc.corrupt or tasks_doc.corrupt:
        # 读不出来就什么都不写：盘上要么没有这条快照，要么坏了，猜一个只会把坏盘写成新盘。
        log.warning("定时回执结算被跳过：%s / %s 读不出来",
                    state_doc.status, tasks_doc.status)
        return SettlementResult(settlement.generation, settlement.client, failed=True,
                                settlement_id=token)
    state = state_doc.value
    tasks = tasks_doc.value

    if settlement.migrate:
        if legacy_of(state):
            entry = legacy_capacity(state, tasks)
            if not store.save_state(with_full(state, *entry), fsync=True):
                return SettlementResult(settlement.generation, settlement.client, failed=True,
                                        settlement_id=token)
        else:
            # 排队期间盘上可能已经迁移；以事务内读到的形态为准。
            entry = (owners_of(state), unattributed_of(state))
        if mark_full is not None:
            mark_full(token, *entry)
        return SettlementResult(settlement.generation, settlement.client, record=entry,
                                settlement_id=token, migrated=True)

    # 1. 容量满：先把归属记下来（写不进去也留在内存侧，下一次重试仍然带着它）。
    recorded = not legacy_of(state)
    if settlement.reported:
        entry = (merge_reported(state, settlement.reported), unattributed_of(state))
        candidate = with_full(state, *entry)
        recorded = store.save_state(candidate, fsync=True)
        if recorded:
            if mark_full is not None:
                mark_full(token, *entry)
        else:
            failed = True
        state = candidate
        record = entry

    # 2. 缺口必须先落盘，之后才允许 ack（对账材料不能只活在内存里）。
    ids = list(settlement.ids)
    if settlement.retired:
        if state.get("receipt_gap"):
            gap = True
            ids.extend(settlement.retired)
            if mark_gap is not None:
                mark_gap(token)
        else:
            candidate = dict(state)
            candidate["receipt_gap"] = True
            if store.save_state(candidate, fsync=True):
                state = candidate
                gap = True
                ids.extend(settlement.retired)
                if mark_gap is not None:
                    mark_gap(token)
            else:
                failed = True      # 保留待对账；下一条照常结算

    # 3. ack：先任务定义，再运行态（与旧的 `ack()` 同序）。
    if ids:
        wanted = set(ids)
        changed = []
        for task in tasks:
            items = task.get("receipt_outbox")
            if not items:
                continue
            kept = [row for row in items if row["receipt"]["sourceEventId"] not in wanted]
            if len(kept) != len(items):
                changed.append((task, items))
                task["receipt_outbox"] = kept
        if changed:
            if store.save_tasks(tasks, host_receipts=tasks_doc.host_receipts,
                                archive_marker=tasks_doc.archive_marker):
                removed = [row["receipt"]["sourceEventId"] for _task, items in changed
                           for row in items if row["receipt"]["sourceEventId"] in wanted]
                task_ids.extend(removed)
                mark_committed(removed)
            else:
                for task, items in changed:      # 盘上没写成功 → 基础快照恢复原样
                    task["receipt_outbox"] = items
                failed = True
        queued = state.get("receipt_outbox") or {}
        dropped = wanted.intersection(queued)
        if dropped:
            candidate = dict(state)
            candidate["receipt_outbox"] = {key: row for key, row in queued.items() if key not in dropped}
            if store.save_state(candidate, fsync=True):
                state = candidate
                state_ids.extend(sorted(dropped))
                mark_committed(state_ids)
            else:
                failed = True

    # 4. 容量恢复：只有"满"这一步有结论（且不是迁移前的旧证据）才轮到它。
    if recorded and settlement.available:
        entry = (available_only(state, settlement.available), unattributed_of(state))
        candidate = with_full(state, *entry)
        if store.save_state(candidate, fsync=True):
            state = candidate
            cleared = entry
            if mark_full is not None:
                mark_full(token, *entry)
        else:
            failed = True

    return SettlementResult(
        settlement.generation, settlement.client,
        tuple(task_ids), tuple(state_ids), record, gap, cleared, settlement.available, failed,
        settlement_id=token,
    )


class ReceiptSettlements:
    """回执结算的**唯一落盘口**：跑在工作线程，GUI 线程只应用它已经落盘的结论。

    为什么要有这一层：结算的四步写盘（含 `fsync`）原来是 GUI 线程上最后一段同步 IO，
    慢盘一次就把界面按住几百毫秒。搬出来之后有三条纪律：

    * **同一条提交顺序**：每一步都走 `SchedulerStore` 的那把写锁（`write_transaction`），
      与 GUI 线程的写互斥；没有第二条写盘路径，也没有旁路文件。GUI 生成快照时也在
      同一把锁内合并本对象尚未 apply 的 ack / 缺口 / 容量差值。
    * **纯数据**：本对象只持有 `store`（纯存储对象）与投递口（`qt_delivery` 的借用句柄，
      不持有任何 QObject）。构造函数里不出现服务、面板或控件。
    * **合并在飞**：一次 drain 把攒下的多条结算放进**同一个事务**顺序执行；期间的新的
      结算排下一轮，不并发、不丢。

    失败不吞：结论里带 `failed`，GUI 侧据此保留待投状态、把"写盘失败"说给用户听；
    重试就是下一次 kick——同一个 id 重投时引擎会答 `replayed`，不会重复执行。
    """

    def __init__(self, store, *, spawn=None) -> None:
        self._store = store
        self._spawn = spawn or actions._spawn
        self._lock = threading.Lock()
        self._queue: list[Settlement] = []
        self._results: list[SettlementResult] = []
        self._running = False
        self._post = None
        #: 已落盘、GUI 还没应用到内存的 ack id（写快照时据此**绝不写回去**）。
        self._committed: set[str] = set()
        #: 同上，但作用于结算写入的缺口与容量事实（GUI 快照必须合并它们）。
        self._gap_tokens: set[int] = set()
        self._full: tuple[int, tuple, bool] | None = None
        self._next_token = 0

    # ---- GUI 线程 -------------------------------------------------------

    def bind(self, post) -> None:
        """接上回 GUI 的投递口（`qt_delivery.borrowed_channel` 的句柄，不是属主）。"""
        self._post = post

    def submit(self, *, generation, ids=(), retired=(), reported=(), available=(),
               client=None, migrate=False) -> bool:
        settlement = Settlement(generation, tuple(ids), tuple(retired), tuple(reported),
                                tuple(available), client, migrate=migrate)
        with self._lock:
            self._queue.append(settlement)
            start = not self._running
            self._running = True
        if not start:
            return True
        try:
            self._spawn("scheduler-receipt-commit", self._drain)
        except Exception:  # noqa: BLE001 - 迁移从 GUI 提交，不能原地写盘
            log.exception("定时回执结算线程未能启动，保留待投项")
            with self._lock:
                pending, self._queue = self._queue, []
                self._running = False
            for item in pending:
                if self._post is not None:
                    self._post(SettlementResult(item.generation, item.client, failed=True))
            return False
        return True

    def busy(self) -> bool:
        with self._lock:
            return self._running

    def take_results(self) -> list[SettlementResult]:
        with self._lock:
            results, self._results = self._results, []
        return results

    def committed_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._committed)

    def pending_facts(self):
        """写快照时要在同一把写锁内合并的结算事实：ack id、缺口、最新容量满形态。"""
        with self._lock:
            full = None if self._full is None else (self._full[1], self._full[2])
            return frozenset(self._committed), bool(self._gap_tokens), full

    def release(self, ids, *, token: int = 0) -> None:
        """GUI 已经把结论应用到内存：这些 id / 事实不再需要"写快照时合并"。"""
        if not ids and not token:
            return
        with self._lock:
            if ids:
                self._committed.difference_update(ids)
            if token:
                self._gap_tokens.discard(token)
                if self._full is not None and self._full[0] == token:
                    self._full = None

    def quiesce(self, apply, *, timeout_s: float = QUIESCE_TIMEOUT_S) -> bool:
        """退出/停用前把在飞结算收口（有界）。返回 False = 结算仍在写盘。

        `apply` 是 GUI 线程上的应用函数：先等在飞的那一轮落盘（最多 `timeout_s`），
        再把**已经落盘**的结论当场应用进内存——退出时那次状态写因此不会把已 ack 的
        回执写回去。等不到就如实返回 False，调用方据此不做那次可能覆盖的写。
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while self.busy():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)
        for result in self.take_results():
            apply(result)
        return True

    # ---- 工作线程 -------------------------------------------------------

    def _mark_committed(self, ids) -> None:
        if not ids:
            return
        with self._lock:
            self._committed.update(ids)

    def _mark_gap(self, token: int) -> None:
        with self._lock:
            self._gap_tokens.add(token)

    def _mark_full(self, token: int, owners, unattributed) -> None:
        with self._lock:
            if self._full is None or token >= self._full[0]:
                self._full = (token, tuple(dict(owner) for owner in owners), bool(unattributed))

    def _drain(self) -> None:
        while True:
            with self._lock:
                batch, self._queue = self._queue, []
                if not batch:
                    self._running = False
                    return
                self._next_token += len(batch)
                tokens = list(range(self._next_token - len(batch) + 1, self._next_token + 1))
            results = []
            try:
                with self._store.write_transaction():
                    for settlement, token in zip(batch, tokens):
                        results.append(_settle(
                            self._store, settlement, self._mark_committed,
                            token=token, mark_gap=self._mark_gap, mark_full=self._mark_full,
                        ))
            except Exception:  # noqa: BLE001 - 结算线程不许把异常抛给线程收尾
                log.exception("定时回执结算失败，保留待投")
                results = [SettlementResult(settlement.generation, settlement.client, failed=True,
                                            settlement_id=token)
                           for settlement, token in zip(batch, tokens)]
            with self._lock:
                self._results.extend(results)
                del self._results[:-MAX_RESULTS]
            post = self._post
            for result in results:
                if post is None or not post(result):
                    with self._lock:
                        self._running = False
                    log.info("定时回执结算没有接收方（服务已收口），结论留在内存")
                    return


class ReceiptOutbox:
    def __init__(self, service):
        self.service = service
        self.capacity = ReceiptCapacity(service)
        self.settlements = ReceiptSettlements(service._store)
        self._write_failed = False

    # ---- 判定面（只读内存真值） ------------------------------------------

    def occurrences_full(self, task=None):
        service = self.service
        queued = service._state.get("receipt_outbox", {})
        reserved = {pending.task_id for pending in service._pending.values()
                    if pending.memory_permit is not None or pending.recovering_memory}
        if task is None or task.get("kind") not in _ONE_SHOT:
            settled = {item["receipt"]["taskId"] for item in queued.values()}
            reserved.update(row["task_id"] for row in service._tasks if row.get("host_receipt_token")
                            and row.get("kind") in _ONE_SHOT and row.get("state") not in _TERMINAL
                            and row["task_id"] not in settled)
        elif task is not None:
            reserved.discard(task["task_id"])
        return len(queued) + len(reserved) >= MAX_PENDING

    def projection_blocked(self, task):
        owner = task.get("host_owner")
        return bool(owner and self.capacity.blocked(owner))

    def creation_blocked(self, task=None):
        projection_full = self.projection_blocked(task) if task is not None else bool(self.capacity.owners())
        if projection_full or self.occurrences_full():
            return True
        outstanding = sum(
            task.get("state") not in _TERMINAL or bool(task.get("receipt_outbox"))
            for task in self.service._tasks if task.get("host_receipt_token")
        )
        return outstanding >= MAX_PENDING

    def queue_occurrence(self, task, now, *, key, planned, status, code):
        if not task.get("host_receipt_token"):
            if task.get("host_owner") and not _global_owner(task):
                # workspace 作用域却没有 token：宿主回执协议被撕了一个口子，必须可查。
                self.service._state["receipt_gap"] = True
                return True
            # 没有宿主、或所有者是 global：没有可投的回执，也就没有要落盘的缺口。
            return False
        state = self.service._state
        pending = state.setdefault("receipt_outbox", {})
        if self.occurrences_full(task):
            state["receipt_gap"] = True
            log.error("定时回执超过待投递上限：%s / %s", task["task_id"], key)
            return True
        item = publication(task, "occurrence", now, key=key, planned=planned, status=status, code=code)
        pending[item["receipt"]["sourceEventId"]] = item
        return True

    def facts(self):
        state = self.service._state
        return {"pending": len(state.get("receipt_outbox", {})) + sum(
                    len(task.get("receipt_outbox", ())) for task in self.service._tasks),
                "gap": bool(state.get("receipt_gap")),
                "projection_full": bool(self.capacity.owners() or self.capacity.unattributed()),
                "projection_full_unattributed": bool(self.capacity.unattributed()),
                "backpressure": self.creation_blocked()}

    def batch(self, *, revocations_only=False):
        grouped = {}
        if not revocations_only:
            for item in self.service._state.get("receipt_outbox", {}).values():
                grouped.setdefault(item["receipt"]["taskId"], []).append(item)
        revocations, priority, ordinary = [], [], []
        for task in self.service._tasks:
            local = task.get("receipt_outbox", ())
            cancelled = [r for r in local if r["receipt"]["phase"] == "cancelled"]
            created = [r for r in local if r["receipt"]["phase"] == "created"]
            occurrences = grouped.get(task["task_id"], [])
            if not (cancelled or created or occurrences):
                continue
            snapshot = dict(task)
            if cancelled:
                revocations.append((snapshot, created + cancelled))
                created = []
            if revocations_only:
                continue
            if task.get("kind") in _ONE_SHOT:
                created += occurrences
                occurrences = []
            if created:
                priority.append((snapshot, created))
            if occurrences:
                ordinary.append((snapshot, occurrences))
        return revocations, priority, ordinary

    # ---- 落盘结论的应用（GUI 线程，唯一入口） ----------------------------

    def apply(self, result: SettlementResult) -> None:
        """把**已经落盘**的结论应用到内存真值——不写盘，也不提前宣称。

        `record` / `gap` / `clear` 三个形态与旧实现逐条对齐：容量满即使写失败也留在内存
        里（那是一个真事实，下一次再持久化）；缺口与容量恢复只认"确实写进去了"。
        """
        if result.record is not None:
            self.capacity.apply_full(*result.record)
        if result.gap:
            self.service._state["receipt_gap"] = True
        if result.task_ids:
            wanted = set(result.task_ids)
            for task in self.service._tasks:
                items = task.get("receipt_outbox")
                if not items:
                    continue
                kept = [row for row in items if row["receipt"]["sourceEventId"] not in wanted]
                if len(kept) != len(items):
                    task["receipt_outbox"] = kept
        if result.state_ids:
            queued = self.service._state.get("receipt_outbox") or {}
            kept = {key: row for key, row in queued.items() if key not in result.state_ids}
            if len(kept) != len(queued):
                self.service._state["receipt_outbox"] = kept
        if result.clear is not None:
            self.capacity.apply_full(*result.clear)
        self._write_failed = bool(result.failed)
        self.settlements.release((*result.task_ids, *result.state_ids),
                                 token=result.settlement_id)

    # ---- 写快照时的排他（同一条提交顺序的另一半） ------------------------

    def settled_state(self, state):
        """落盘用的运行态（调用方在 `store.write_transaction()` 内调用）。

        合并结算线程已经落盘、GUI 还没应用的 ack / 缺口 / 容量事实：内存真值可以比盘
        旧一步，这一份快照不许把盘上刚写下的结论倒退回去；GUI 自己的新写保留原样。
        """
        ids, gap, full = self.settlements.pending_facts()
        if not isinstance(state, dict):
            return state
        current = state
        queued = current.get("receipt_outbox")
        if ids and queued and ids.intersection(queued):
            current = {**current, "receipt_outbox": {key: row for key, row in queued.items()
                                                    if key not in ids}}
        if gap and not current.get("receipt_gap"):
            current = {**current, "receipt_gap": True}
        if full is not None:
            candidate = with_full(current, *full)
            if candidate != current:
                current = candidate
        return current

    def settled_tasks(self, tasks):
        """同上，作用在任务定义上（调用方同样在 `store.write_transaction()` 内调用）。"""
        ids = self.settlements.committed_ids()
        if not ids or not any(task.get("receipt_outbox") for task in tasks):
            return tasks
        settled = []
        for task in tasks:
            items = task.get("receipt_outbox")
            if not items:
                settled.append(task)
                continue
            kept = [row for row in items if row["receipt"]["sourceEventId"] not in ids]
            settled.append({**task, "receipt_outbox": kept} if len(kept) != len(items) else task)
        return settled

    @property
    def write_failed(self) -> bool:
        """上一次结算有没有写盘失败（面板/事实行的唯一读数）。"""
        return self._write_failed
