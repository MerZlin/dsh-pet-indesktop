from __future__ import annotations

import hashlib
import itertools
import json
import logging
import threading
import weakref
from contextlib import contextmanager
from datetime import timezone

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from .. import qt_delivery
from ..harness_client.instance_facts import same_path
from . import actions
from .receipt_capacity import legacy_of, same_owner

MAX_PENDING = 256
#: 整轮投递什么都没落下时的重投间隔（毫秒）。回执在盘上，重投按 `sourceEventId`
#: 幂等（引擎答 `replayed`，不会重复执行），所以这里只限制"一轮失败"的重试预算。
RETRY_DELAYS_MS = (250, 750, 2000)
log = logging.getLogger(__name__)

#: 结算结论的落点登记表（GUI 线程侧唯一持有者）。worker 只拿 `borrowed_channel` 的句柄
#: ——一枚记号，**不持有** `ReceiptPublisher` 这个 QObject。
_SURFACES = qt_delivery.SurfaceRegistry("scheduler-receipts")
_TOKENS = itertools.count(1)


def publication(task, phase, now, *, key="", planned="", status="", code=""):
    token = task.get("host_receipt_token")
    if not token:
        return None
    owner = task["host_owner"]
    source = task["host_source"]
    task_id = task["task_id"]
    origin = {field: row[field_name] for row, field, field_name in (
        (owner, "profileId", "profile_id"), (owner, "backendId", "backend_id"),
        (owner, "workspaceId", "workspace_id"), (source, "sessionId", "session_id"),
        (source, "branchId", "branch_id"), (source, "turnId", "turn_id"),
        (source, "operationId", "operation_id"),
    )}
    binding = ["schedule-receipt-v1", origin, owner["product_id"], task_id, phase, key]
    identity = hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")).hexdigest()
    recorded_at = now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    planned_at = planned.removesuffix("Z") + ".000Z" if planned else recorded_at
    receipt = {
        "sourceEventId": identity, "taskId": task_id, "occurrenceKey": key,
        "phase": phase, "origin": origin, "productId": owner["product_id"],
        "plannedAt": planned_at, "recordedAt": recorded_at,
        "status": status or phase, "code": code,
    }
    source = task.get("host_cancel_source") if phase == "cancelled" else None
    if source is not None:
        receipt["schemaVersion"] = 2
        receipt["cancelSource"] = {wire: source[local] for wire, local in (
            ("sessionId", "session_id"), ("branchId", "branch_id"),
            ("turnId", "turn_id"), ("operationId", "operation_id"),
        )}
        if proof := source.get("delivery_proof"):
            receipt["cancelSource"]["deliveryProof"] = proof
    return {"receiptToken": token, "receipt": receipt}


def _matches_owner(client, task):
    facts = getattr(getattr(client, "hello", None), "instance_facts", None)
    owner = task["host_owner"]
    return (facts is not None and facts.profile_id == owner["profile_id"]
            and facts.backend_id == owner["backend_id"]
            and same_path(facts.store_root, owner["store_id"]))


def _capacity_available(client):
    instance = {"instanceId": client.instance_id, "instanceEpoch": client.instance_epoch}
    result = client.call("scheduleHost.maintainProjection", instance)
    if (not isinstance(result, dict) or result.get("kind") != "scheduleProjectionCapacity"
            or result.get("instanceId") != instance["instanceId"]
            or type(result.get("instanceEpoch")) is not int
            or result["instanceEpoch"] != instance["instanceEpoch"]):
        return False
    capacity = result.get("capacity")
    return (isinstance(capacity, dict) and type(capacity.get("generation")) is int
            and capacity["generation"] >= 0
            and all(type(capacity.get(field)) is int and capacity[field] > 0
                    for field in ("receiptSlots", "bindingSlots")))


class _DeliveryJob:
    """一轮投递：**纯数据 + 纯对象**（worker 帧里没有服务、没有 QObject）。

    旧实现把 `self`（`ReceiptPublisher`，一个 QObject）连同它的绑定方法一起交给线程：
    worker 的最后一拍于是在非 GUI 线程上放手这个 wrapper。这里只带

    * `pending` / `owners` / `recovered`：投递快照（纯数据）；
    * `client` / `lease_for`：连接与租约（普通对象与普通函数）；
    * `stopped`：`threading.Event`（GUI 写、worker 读）；
    * `settlements`：回执结算的落盘口（纯 Python 对象，只持有 store）。
    """

    __slots__ = ("client", "pending", "owners", "recovered", "lease_for", "stopped",
                 "settlements", "generation")

    def __init__(self, *, client, pending, owners, recovered, lease_for, stopped,
                 settlements, generation) -> None:
        self.client = client
        self.pending = pending
        self.owners = owners
        self.recovered = recovered
        self.lease_for = lease_for
        self.stopped = stopped
        self.settlements = settlements
        self.generation = generation

    def run(self) -> None:
        acknowledged, retired, reported, available = [], [], [], []
        try:
            for index, groups in enumerate(self.pending):
                for task, items in groups:
                    if index and self.stopped.is_set():
                        break
                    owner = task["host_owner"]
                    if index == 2 and any(same_owner(owner, full) for full in reported):
                        continue
                    try:
                        with _connection(self.client, self.lease_for, task) as active:
                            for item in items:
                                if index and self.stopped.is_set():
                                    break
                                outcome = _publish(active, item, acknowledged, retired)
                                if outcome == "receipt_limit":
                                    if not any(same_owner(owner, full) for full in reported):
                                        reported.append(owner)
                                    if index == 2:
                                        break
                    except Exception:  # noqa: BLE001 - keep this chain pending and continue with others
                        log.warning("Harness 定时回执待投递：%s", task["task_id"])
            if not self.recovered and not self.stopped.is_set():
                maintenance = [*self.owners, *(owner for owner in reported
                                               if not any(same_owner(owner, known) for known in self.owners))]
                for owner in maintenance:
                    if self.stopped.is_set():
                        break
                    try:
                        with _connection(self.client, self.lease_for, {"host_owner": owner}) as active:
                            if _capacity_available(active):
                                available.append(owner)
                    except Exception:  # noqa: BLE001 - no positive proof for this owner
                        log.debug("定时回执容量维护未完成", exc_info=True)
        finally:
            # 投递结论交给结算口：落盘在工作线程上完成，GUI 只应用"已经落盘"的那一份。
            self.settlements.submit(
                generation=self.generation,
                ids=tuple(acknowledged), retired=tuple(retired),
                reported=tuple(reported), available=tuple(available), client=self.client,
            )


@contextmanager
def _connection(client, lease_for, task):
    if _matches_owner(client, task) and getattr(client, "failure", None) is None:
        yield client
        return
    with lease_for(task) as active:
        if not _matches_owner(active, task):
            raise ValueError("schedule receipt connection owner mismatch")
        yield active


class ReceiptPublisher(QObject):
    """投递的调度面（GUI 线程）：起 worker、收结算结论、把结论应用到内存。

    `completed` 不再是"worker 的收口"，而是"结算已经落盘"那一步的回音——它仍然只由
    GUI 线程的排空点落成 `emit`（worker 拿的是 `borrowed_channel` 的句柄）。
    """

    completed = Signal(object)

    def __init__(self, service, lease_for):
        super().__init__(service)
        self._service = service
        self._lease_for = lease_for
        self._running = False
        self._again = False
        self._next_client = None
        #: 代次：`reload()` 之后到达的旧结论不许再改内存（内存已经按盘上重读过）。
        self._generation = 0
        #: GUI 写、worker 读的"服务已收口"记号（纯 Event，worker 因此不需要服务）。
        self._stopped = threading.Event()
        self._stopped.set()
        #: 一轮失败之后的重投（静态 `singleShot` + 令牌：不新增服务树的子 QTimer，
        #: 停用/重读时令牌换代，已排上的那一拍自己作废）。
        self._retry_token = 0
        self._retry_attempt = 0
        self.completed.connect(self._settled, Qt.ConnectionType.QueuedConnection)
        #: worker 手里的投递口：只有一枚记号，没有 QObject。
        self._token = next(_TOKENS)
        _SURFACES.track(self._token, self)
        self._service._receipt_outbox.settlements.bind(
            qt_delivery.borrowed_channel(_SURFACES, self._token, "completed"))

    # ---- 生命周期 -------------------------------------------------------

    def resumed(self) -> None:
        self._stopped.clear()

    def on_stopped(self) -> None:
        self._cancel_retry()
        self._stopped.set()

    def reloaded(self) -> None:
        """盘上真值重读过：之前那一代结论不再应用（它们的 id 已经按盘上算过了）。"""
        self._cancel_retry()
        self._retry_attempt = 0
        self._generation += 1

    def _cancel_retry(self) -> None:
        self._retry_token += 1

    # ---- 投递 -----------------------------------------------------------

    def kick(self, client=None, *, recovered=(), retry=False):
        if not retry:
            # 外部（服务/连接就绪/上一轮有进展）发起的投递重新拿到一整轮重试预算。
            self._cancel_retry()
            self._retry_attempt = 0
        if self._running:
            self._again = True
            if client is not None:
                self._next_client = client
            return
        started = self._service.started
        revocations_only = not started
        outbox = self._service._receipt_outbox
        if started and legacy_of(self._service._state):
            self._stopped.clear()
            self._running = True
            outbox.settlements.submit(generation=self._generation, client=client, migrate=True)
            return
        pending = self._service._receipt_batch(revocations_only=revocations_only)
        if recovered:
            pending = tuple([(task, items) for task, items in groups
                             if any(same_owner(task["host_owner"], owner) for owner in recovered)]
                            for groups in pending)
        owners = () if recovered or revocations_only else tuple(outbox.capacity.owners())
        if not any(pending) and not owners:
            return
        self._running = True
        if started:
            self._stopped.clear()
        else:
            self._stopped.set()
        job = _DeliveryJob(client=client, pending=pending, owners=owners, recovered=bool(recovered),
                           lease_for=self._lease_for, stopped=self._stopped,
                           settlements=self._service._receipt_outbox.settlements,
                           generation=self._generation)
        try:
            actions._spawn("scheduler-receipts", job.run)
        except Exception:  # noqa: BLE001 - durable outbox remains available for the next kick
            self._running = False
            log.warning("定时回执投递未能启动")

    def _settled(self, result) -> None:
        """GUI 线程：应用**已经落盘**的结算结论，再决定要不要立刻再投一轮。"""
        stale = result.generation != self._generation
        outbox = self._service._receipt_outbox
        try:
            if not stale:
                before = outbox.write_failed
                outbox.apply(result)
                if result.failed and not before:
                    self._service._note_receipt_write_failure()
            elif result.failed:
                log.info("定时回执结算的迟到结论（盘上已经重读），本条不应用")
        finally:
            outbox.settlements.release((*result.task_ids, *result.state_ids))
            self._service.receipt_status_changed.emit()
            self._running = False
            if self._again:
                self._again = False
                next_client, self._next_client = self._next_client, None
                self._service.publish_receipts(
                    next_client if next_client is not None else result.client)
            elif not stale and result.migrated and self._service.started:
                self.kick(result.client)
            elif not stale and result.clear is not None:
                self.kick(result.client, recovered=result.available)
            elif stale or not self._should_retry(result):
                self._cancel_retry()
                self._retry_attempt = 0
            else:
                self._retry_later()

    def _should_retry(self, result) -> bool:
        """这一轮之后还有没有"再投一次会有意义"的待投项。

        * 容量已恢复（`clear`）：当场由上面那条分支重投，不走定时器；
        * 引擎明说回执存储已满（`record`）：重投只会再撞同一堵墙，等容量恢复的那次结算
          自己重投；写盘失败则另算（回执确实还没出档）；
        * 其余情况（整轮失败，或一轮里只投出去一部分）：盘上还有待投项就再试。
        """
        if result.clear is not None:
            return False
        if result.record is not None and not result.failed:
            return False
        return bool(self._service.receipt_delivery_facts()["pending"])

    def _retry_later(self) -> None:
        """这一轮没把待投档清干净（整轮不可达，或只投出去一部分）：稍后自己再投一次。

        没有这条重试，一次瞬时失败就把回执留在待投档里，直到下一次与投递无关的调度
        动作顺手 `publish_receipts()`——真机上那可能很久。重投按 `sourceEventId` 幂等，
        引擎答 `replayed`，因此不重复执行；等待发生在 GUI 线程的 `QTimer.singleShot` 上，
        不阻塞界面，也不在服务树里新养一只常驻定时器。
        """
        if self._stopped.is_set() or self._retry_attempt >= len(RETRY_DELAYS_MS):
            return
        if not self._service.receipt_delivery_facts()["pending"]:
            return
        token = self._retry_token = self._retry_token + 1
        self._retry_attempt += 1
        callback = weakref.WeakMethod(self._retry_due)

        def due() -> None:
            bound = callback()
            if bound is not None:
                bound(token)

        QTimer.singleShot(RETRY_DELAYS_MS[self._retry_attempt - 1], due)

    def _retry_due(self, token: int) -> None:
        """排上的那一拍已经作废（停用/重读/新的投递）就不再重投。"""
        if self._retry_token == token:
            self.kick(retry=True)


def _publish(client, item, acknowledged, retired):
    result = client.call("scheduleHost.publishReceipt", item)
    outcome = result.get("outcome") if isinstance(result, dict) and result.get("kind") == "scheduleReceipt" else None
    receipt = item["receipt"]
    if outcome in ("accepted", "replayed"):
        acknowledged.append(receipt["sourceEventId"])
    elif outcome == "retired" and receipt["phase"] == "occurrence":
        retired.append(receipt["sourceEventId"])
    elif outcome == "cancel_proof_missing":
        log.warning("Harness 取消投影缺少原始交付证明，保留待对账：%s", receipt["sourceEventId"])
    else:
        log.warning("Harness 拒收定时回执：%s (%s)", receipt["sourceEventId"], outcome)
    return outcome
