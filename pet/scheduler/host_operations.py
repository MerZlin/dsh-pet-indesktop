"""Product-side scheduleHost operations. The caller supplies verified turn facts, not model arguments."""
from __future__ import annotations

import logging
import re
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from threading import Lock
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QObject, QThread, Qt, Signal
from PySide6.QtWidgets import QApplication

from ..harness_client.schedule_host import AdmissionTicket as AdmissionTicket
from ..services.scheduler import set_scheduler_enabled
from . import model, policy, store, timeline
from .create_confirm import QtScheduleConfirm, cancel_card
from .harness_memory_action import digest as _digest
from .harness_receipts import publication
from .receipt_archive import ArchiveUnavailable
from .receipt_outbox import CancelSource, cancellation_version

if TYPE_CHECKING:
    from collections.abc import Callable

    from .service import SchedulerService

Verb = Literal["create", "list", "cancel"]
_KIND = Literal["notify", "remember"]
_LIST_LIMIT = 20
_VOLATILE_LIMIT = 256
_PENDING_KEYS_LIMIT = 128
_TASK_ID = re.compile(r"[0-9a-f]{32}")
_ABSOLUTE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})", re.ASCII)
_ACTIVE = (model.STATE_ENABLED, model.STATE_PAUSED)
_ACCEPTED_TERMINAL = frozenset({"created", "cancelled", "denied", "expired", "outcome_unknown",
                               "candidate", "not_found", "limit_exceeded", "read_only"})
_RETRYABLE_REJECTIONS = frozenset({"no_surface", "service_unavailable", "service_disabled", "enable_failed"})
log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HostContext:
    character: str
    profile_id: str
    backend_id: str
    product_id: str
    store_id: str
    workspace_id: str
    session_id: str
    branch_id: str
    turn_id: str
    operation_id: str
    deadline: datetime
    write_allowed: bool = True
    still_current: Callable[[], bool] | None = None
    admission_ticket: AdmissionTicket | None = None
    receipt_token: str = field(default="", repr=False)

    def owner(self, *, scope="workspace") -> dict[str, str]:
        owner = {name: getattr(self, name) for name in (
            "character", "profile_id", "backend_id", "product_id", "store_id",
        )}
        owner["scope"] = str(scope)
        if scope == "workspace":
            owner["workspace_id"] = self.workspace_id
        return owner

    def has_workspace(self) -> bool:
        """这条连接有没有绑定工作区（无工作区的会话只能拥有 `scope=global` 的提醒）。"""
        return bool(self.workspace_id)

    def turn_key(self) -> str:
        return _digest(self.owner(), self.session_id, self.branch_id, self.turn_id)

    def valid(self, *, scope="workspace") -> bool:
        """自洽检查。`scope=global` 的 operation **不要求**工作区：它不拥有任何工作区。

        工作区那一档的 `workspace_id` 由 :meth:`owner` 带进检查，所以空串照旧不通过；
        全局那一档只多看一眼"真给了工作区的话它也得是干净的"。
        """
        peers = [*self.owner(scope=scope).values(), self.session_id, self.branch_id,
                 self.turn_id, self.operation_id]
        if scope == "global" and self.workspace_id:
            peers.append(self.workspace_id)
        return (isinstance(self.deadline, datetime) and self.deadline.utcoffset() is not None
                and model.valid_character_id(self.character)
                and all(isinstance(value, str) and value == value.strip() and 0 < len(value) <= 256
                        and all(char.isprintable() for char in value) for value in peers)
                and isinstance(self.receipt_token, str)
                and (not self.receipt_token or re.fullmatch(r"[0-9a-f]{64}", self.receipt_token) is not None))


@dataclass(frozen=True, slots=True)
class TaskSummary:
    task_id: str
    title: str
    action: _KIND
    state: str
    next_at: str


@dataclass(frozen=True, slots=True)
class Receipt:
    status: str
    task_id: str = ""
    next_at: str = ""
    code: str = ""
    enabled_changed: bool = False
    execution_available: bool = True
    current_state: str = "unknown"
    tasks: tuple[TaskSummary, ...] = ()
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _Create:
    action: _KIND
    text: str
    title: str
    kind: str
    schedule: dict
    scope: str = "workspace"

    def draft(self, context: HostContext) -> dict:
        action = {"class": policy.ACTION_NOTIFY, "text": self.text}
        if self.action == "remember":
            action.update({"class": model.ACTION_HARNESS_MEMORY, "scope": "workspace", "kind": "fact"})
        return {"title": self.title, "kind": self.kind, "schedule": self.schedule,
                "action": action, "character": context.character}


@dataclass(frozen=True, slots=True)
class _Operation:
    context: HostContext
    verb: Verb
    value: _Create | str | None
    key: str
    digest: str
    intent: str
    equivalent: str
    scope: str = "workspace"
    delivery_proof: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class _Waiter:
    future: Future[Receipt]
    current: Callable[[], bool] | None
    ticket: AdmissionTicket | None
    deadline: datetime
    trusted: bool


@dataclass(slots=True)
class _Pending:
    op: _Operation
    task: dict
    anchor: datetime
    service: SchedulerService
    generation: int
    enable: bool
    first_at: str = ""
    waiters: dict[str, list[_Waiter]] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    trusted: bool = False
    #: 这一次的确认卡 token（**纯数据**）。卡本身由 `QtScheduleConfirm._dialogs` 持有：
    #: 这里要是挂 QDialog，那这份载荷就多出一条"由谁最后释放"的路，而它并不是卡的属主。
    card_token: int = 0


class _Invalid(ValueError):
    pass


def _text(value, cap: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > cap:
        raise _Invalid
    if value != model.clean_text(value, limit=cap):
        raise _Invalid
    return value


def _absolute(value: str) -> str:
    if len(value) > 25 or not _ABSOLUTE.fullmatch(value):
        raise _Invalid
    parsed = timeline.parse_iso_utc(value)
    if parsed is None:
        raise _Invalid
    return timeline.format_iso_utc(parsed)


def _create(params: dict) -> _Create:
    if params.keys() - {"action", "text", "title", "when", "every", "scope"}:
        raise _Invalid
    scope = params.get("scope", "workspace")
    if scope not in ("workspace", "global"):
        raise _Invalid
    action = params.get("action")
    if action not in ("notify", "remember"):
        raise _Invalid
    if scope == "global" and action != "notify":
        raise _Invalid("workspace_required")
    cap = model.CARD_PARAM_CHARS if action == "remember" else model.MAX_NOTIFY_TEXT_CHARS
    text = _text(params.get("text"), cap)
    default = "定时记忆" if action == "remember" else "定时提醒"
    title = _text(params["title"], model.MAX_TITLE_CHARS) if "title" in params else default
    if "every" in params:
        if action == "remember":
            raise _Invalid(model.REJECT_MEMORY_ONESHOT_ONLY)
        if "when" in params:
            raise _Invalid
        return _Create(action, text, title, timeline.KIND_EVERY, _repeat(params["every"]), scope)
    when = params.get("when")
    if type(when) is int and -model.MAX_PERIOD_S <= when <= model.MAX_PERIOD_S:
        kind, schedule = timeline.KIND_AFTER, {"delay_s": when}
    elif isinstance(when, str):
        kind, schedule = timeline.KIND_AT, {"at_utc": _absolute(when)}
    else:
        raise _Invalid
    return _Create(action, text, title, kind, schedule, scope)


def _repeat(value) -> dict:
    if not isinstance(value, dict):
        raise _Invalid
    if value.keys() == {"period_s"} and type(value["period_s"]) is int:
        if not model.MIN_PERIOD_S <= value["period_s"] <= model.MAX_PERIOD_S:
            raise _Invalid(model.REJECT_PERIOD_TOO_SHORT)
        return dict(value)
    hhmm = value.get("anchor_local_hhmm")
    if (value.keys() - {"anchor_local_hhmm", "days"} or not isinstance(hhmm, str)
            or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", hhmm)):
        raise _Invalid
    days = value.get("days", "daily")
    if days == "daily":
        return {"anchor_local_hhmm": hhmm, "days": days}
    if (not isinstance(days, list) or not 1 <= len(days) <= 7
            or any(type(day) is not int or not 1 <= day <= 7 for day in days)):
        raise _Invalid
    return {"anchor_local_hhmm": hhmm, "days": sorted(set(days))}


def _parse(context: HostContext, verb: Verb, params: object) -> _Operation:
    if not isinstance(context, HostContext) or not isinstance(params, dict):
        raise _Invalid
    delivery_proof = ""
    if verb == "create":
        value = _create(params)
        payload = asdict(value)
        equivalent = _digest(value.action, value.text, value.kind, value.schedule, value.scope)
    elif verb == "cancel":
        value = params.get("taskId")
        delivery_proof = params.get("deliveryProof", "")
        if (params.keys() - {"deliveryProof"} != {"taskId"} or not isinstance(value, str)
                or not _TASK_ID.fullmatch(value) or not isinstance(delivery_proof, str)
                or ("deliveryProof" in params and not re.fullmatch(r"[0-9a-f]{64}", delivery_proof))):
            raise _Invalid
        payload = {"taskId": value}
        equivalent = _digest(value)
    elif verb == "list" and set(params) <= {"scope"}:
        scope = params.get("scope", "workspace")
        if scope not in ("workspace", "global"):
            raise _Invalid
        value = None
        payload = {"scope": scope}
        equivalent = str(scope)
    else:
        raise _Invalid
    scope = value.scope if isinstance(value, _Create) else str(payload.get("scope", "workspace"))
    # 取消由任务自己的归属决定作用域（同一份 owner 的 workspace 与 global 都认），
    # 所以它不挑工作区：没有工作区的连接照样能取消自己那条全局提醒。
    needed = scope if verb != "cancel" else ("workspace" if context.has_workspace() else "global")
    if verb != "cancel" and scope == "workspace" and not context.has_workspace():
        raise _Invalid("workspace_required")
    if not context.valid(scope=needed):
        raise _Invalid
    turn = context.turn_key()
    digest = _digest(payload)
    return _Operation(context, verb, value, _digest("scheduleHost.v1", turn, context.operation_id, verb),
                      digest, _digest(turn, verb, equivalent), equivalent, scope, delivery_proof)


def _owned(task: dict, context: HostContext, *, scope="workspace") -> bool:
    return task.get("host_owner") == context.owner(scope=scope) and task.get("character") == context.character


def _any_owned(task: dict, context: HostContext) -> bool:
    """同一条 owner 的两种作用域都认：取消按任务自己的归属走，不猜调用方想的是哪一档。"""
    return any(_owned(task, context, scope=scope) for scope in ("workspace", "global"))


def _record(op: _Operation, result: Receipt, *, counts_confirmation=False) -> dict:
    return {"digest": op.digest, "intent": op.intent, "status": result.status, "task_id": result.task_id,
            "next_at": result.next_at, "code": result.code, "enabled_changed": result.enabled_changed,
            "execution_available": result.execution_available,
            "confirmation_turn": op.context.turn_key() if counts_confirmation else ""}


def _receipt(row: dict, digest: str) -> Receipt:
    try:
        if not all(isinstance(row[key], str) for key in ("digest", "status", "task_id", "next_at", "code")):
            return Receipt("outcome_unknown")
        if type(row["enabled_changed"]) is not bool or type(row["execution_available"]) is not bool:
            return Receipt("outcome_unknown")
        if row["digest"] != digest:
            return Receipt("conflict")
        if row["status"] == "pending":
            return Receipt("outcome_unknown")
        return Receipt(row["status"], row["task_id"], row["next_at"], row["code"],
                       row["enabled_changed"], row["execution_available"])
    except KeyError:
        return Receipt("outcome_unknown")


class HostOperations(QObject):
    """One arbiter per product instance. submit/verify queue to the scheduler's GUI writer."""

    _queued = Signal(object, object, bool)
    _decided = Signal(object, str)
    _archive_staged = Signal(object, object)
    _archive_resume = Signal(object, object)
    _ticket_revoked_signal = Signal(object, object)

    @classmethod
    def for_app(cls, app, *, clock=None) -> HostOperations:
        current = getattr(app, "_schedule_host_operations", None)
        if current is None:
            current = cls(app, clock=clock)
            app._schedule_host_operations = current
        return current

    def __init__(self, app, *, clock=None) -> None:
        qt = QApplication.instance()
        if not isinstance(qt, QApplication) or qt.thread() is not QThread.currentThread():
            raise RuntimeError("scheduleHost must be assembled on the GUI thread")
        super().__init__()
        self._app = app
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._pending: _Pending | None = None
        self._durable: dict[str, dict] = {}
        self._durable_archive: dict[str, object] = {}
        self._volatile: dict[str, dict] = {}
        self._admission_lock = Lock()
        self._closed = False
        self._unadmitted: set[Future[Receipt]] = set()
        self._archiving: Future[Receipt] | None = None
        self._archive_staged.connect(self._finish_archive, Qt.ConnectionType.QueuedConnection)
        self._archive_resume.connect(self._resume_archive, Qt.ConnectionType.QueuedConnection)
        self._queued.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)
        self._decided.connect(self._resolve, Qt.ConnectionType.QueuedConnection)
        self._ticket_revoked_signal.connect(self._ticket_revoked, Qt.ConnectionType.QueuedConnection)

    def submit(self, context: HostContext, verb: Verb, params: object) -> Future[Receipt]:
        """Explicit local submission. Transport callers must use submit_transport."""
        return self._enqueue(context, verb, params, verify=False, trusted=True)

    def submit_transport(self, context: HostContext, verb: Verb, params: object) -> Future[Receipt]:
        """Admit only while a live, revocable ticket remains unclaimed."""
        if context.admission_ticket is None or context.still_current is None:
            return self._completed(Receipt("invalid", code="missing_admission_ticket"))
        try:
            if not context.still_current():
                return self._completed(Receipt("withdrawn"))
        except Exception:  # noqa: BLE001 - a broken transport ticket is invalid
            return self._completed(Receipt("withdrawn"))
        return self._enqueue(context, verb, params, verify=False, trusted=False)

    def verify(self, context: HostContext, verb: Verb, params: object) -> Future[Receipt]:
        if context.still_current is not None:
            try:
                if not context.still_current():
                    return self._completed(Receipt("withdrawn"))
            except Exception:  # noqa: BLE001 - transport verification requires a live ticket
                return self._completed(Receipt("withdrawn"))
        return self._enqueue(context, verb, params, verify=True, trusted=True)

    def submit_local(self, context: HostContext, verb: Verb, params: object) -> Future[Receipt]:
        return self._enqueue(context, verb, params, verify=False, trusted=True)

    @staticmethod
    def _completed(receipt):
        future = Future()
        future.set_result(receipt)
        return future

    def _enqueue(self, context, verb, params, *, verify, trusted) -> Future[Receipt]:
        future: Future[Receipt] = Future()
        try:
            op = _parse(context, verb, params)
        except (TypeError, ValueError, OverflowError) as exc:
            future.set_result(Receipt("invalid", code=str(exc) if isinstance(exc, _Invalid) else ""))
            return future
        if not trusted and context.still_current is None:
            future.set_result(Receipt("invalid", code="missing_admission_ticket"))
            return future
        with self._admission_lock:
            if not self._closed:
                self._unadmitted.add(future)
                self._queued.emit((op, trusted), future, verify)
                return future
        future.set_result(Receipt("withdrawn"))
        return future

    def _store(self) -> store.SchedulerStore:
        service = self._app.scheduler_service
        if service is not None:
            return service._store
        config = self._app.config
        return store.SchedulerStore(config.dir, getattr(config, "instance_id", ""))

    def _document(self) -> store.LoadResult:
        return self._store().load_tasks()

    def _dispatch(self, op: _Operation, future: Future[Receipt], verify: bool) -> None:
        with self._admission_lock:
            if future not in self._unadmitted:
                return
            self._unadmitted.remove(future)
        if not future.set_running_or_notify_cancel():
            return
        op, trusted = op
        self._run_admission(op, future, verify=verify, trusted=trusted)

    def _run_admission(self, op, future, *, verify, trusted, archived_once=False) -> None:
        try:
            result = self._admit(op, future, verify=verify, trusted=trusted, archived_once=archived_once)
        except ArchiveUnavailable:
            result = Receipt("outcome_unknown", code="receipt_archive_unavailable")
        except Exception:  # noqa: BLE001 - the transport gets no internal errors or paths
            log.exception("定时宿主请求处理失败")
            result = Receipt("outcome_unknown")
        if result is not None:
            future.set_result(result)

    def _admit(self, op: _Operation, future: Future[Receipt], *, verify: bool, trusted: bool,
               archived_once: bool) -> Receipt | None:
        if not verify and not self._current_for(op, trusted):
            return Receipt("expired" if self._clock() >= op.context.deadline else "withdrawn")
        pending = self._pending
        doc = self._document()
        if doc.status == "corrupt":
            return Receipt("outcome_unknown")
        if not verify and not self._current_for(op, trusted):
            return Receipt("expired" if self._clock() >= op.context.deadline else "withdrawn")
        receipts = doc.host_receipts if verify else doc.host_receipts | self._durable | self._volatile
        previous = receipts.get(op.key)
        if verify and previous is None and op.key in self._durable:
            previous = self._durable[op.key]
            historical = _receipt(previous, op.digest)
            archive_ref = self._durable_archive.get(op.key)
            archive = archive_ref[0] if archive_ref else None
            marker = archive_ref[1] if archive_ref else None
            try:
                digest = archive.lookup_exact(marker, op.key) if archive else None
            except ArchiveUnavailable:
                return replace(Receipt("outcome_unknown", code="receipt_archive_unavailable"),
                               current_state=self._current_task_state(historical.task_id))
            if digest != op.digest:
                return replace(Receipt("outcome_unknown"), current_state=self._current_task_state(historical.task_id))
            return replace(historical, current_state=self._current_task_state(historical.task_id))
        if verify:
            if previous is not None:
                historical = _receipt(previous, op.digest)
                return replace(historical, current_state=self._current_task_state(historical.task_id))
            archived = self._archive_lookup(op, doc)
            historical = self._archived(archived.digest, op.digest)
            if archived.digest is not None:
                self._durable_archive[op.key] = (self._store().receipt_archive, doc.archive_marker)
                self._durable[op.key] = _record(op, historical)
            return replace(historical, current_state=self._current_task_state(historical.task_id))
        if pending is not None and op.key in pending.waiters:
            if not self._waiter_current(_Waiter(future, op.context.still_current, op.context.admission_ticket,
                                                op.context.deadline, trusted)): 
                return Receipt("withdrawn")
            if pending.digests[op.key] != op.digest:
                return Receipt("conflict")
            if previous is None or previous.get("status") != "pending":
                return Receipt("outcome_unknown")
            return self._join(pending, op, future, trusted=trusted)
        if previous is not None:
            prior = _receipt(previous, op.digest)
            if prior.status == "conflict" or prior.status in _ACCEPTED_TERMINAL:
                return prior
            return self._bind_rejection(op, previous, prior)
        archived = self._archive_lookup(op, doc) if op.verb != "list" else None
        if archived is not None and archived.digest is not None:
            archived_receipt = self._archived(archived.digest, op.digest)
            self._durable_archive[op.key] = (self._store().receipt_archive, doc.archive_marker)
            self._durable[op.key] = _record(op, archived_receipt)
            return archived_receipt
        if op.key in self._durable:
            prior = self._durable[op.key]
            return Receipt("conflict") if prior.get("digest") != op.digest else _receipt(prior, op.digest)
        if op.verb == "list":
            return self._list(op.context, doc.value, scope=op.scope)
        if not op.context.write_allowed:
            return self._persist_result(op, doc, Receipt("read_only"))
        if self._archiving is not None:
            return Receipt("busy")
        if not self._current_for(op, trusted):
            return Receipt("withdrawn")
        if not archived_once and pending is None and self._surface(self._app.scheduler_service):
            old = self._store().receipts_to_archive(doc)
            if old:
                self._durable_archive[op.key] = (self._store().receipt_archive, doc.archive_marker)
                self._stage_archive(op, future, doc, old, trusted=trusted)
                return None
        if pending is not None and len(pending.waiters) >= _PENDING_KEYS_LIMIT:
            return Receipt("busy")
        if pending is not None:
            if pending.op.intent != op.intent:
                return Receipt("busy")
            if not self._persist(op, doc, Receipt("pending")):
                return Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)
            return self._join(pending, op, future, trusted=trusted)
        same = next((row for row in receipts.values() if row.get("intent") == op.intent), None)
        if same is not None:
            result = _receipt(same, same.get("digest", ""))
            if result.status in _ACCEPTED_TERMINAL:
                return Receipt("conflict") if op.digest != same.get("digest") else result
            if not self._persist(op, doc, result):
                return Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)
            return result
        if archived is not None and archived.same_intent:
            return Receipt("outcome_unknown")
        return self._propose(op, future, doc, archived.confirmed if archived is not None else 0, trusted=trusted)

    @staticmethod
    def _complete(future, result):
        if not future.done():
            future.set_result(result)

    def _stage_archive(self, op, future, document, old, *, trusted) -> None:
        from .actions import _spawn

        disk = self._store()
        service = self._app.scheduler_service
        switch = bool(self._app.config.get("scheduler_enabled", False))
        work = (op, future, document, old, service, switch,
                service._host_generation if service is not None else None, trusted)
        self._archiving = future

        def stage():
            try:
                marker = disk.stage_receipt_archive(document, old)
            except Exception:  # noqa: BLE001 - any staging error releases the GUI reservation
                log.exception("无法暂存定时操作归档")
                marker = None
            with self._admission_lock:
                if not self._closed:
                    self._archive_staged.emit(work, marker)

        try:
            _spawn("scheduler-receipt-archive", stage)
        except Exception:  # noqa: BLE001 - release reservation and preserve retryable outbox
            self._archiving = None
            self._record_proposal_rejection(op, self._document(),
                                           Receipt("task_failed", code=model.REJECT_STORE_BLOCKED))
            self._complete(future, Receipt("task_failed", code=model.REJECT_STORE_BLOCKED))

    def _finish_archive(self, work, marker) -> None:
        op, future, document, old, original_service, switch, generation, trusted = work
        if self._archiving is not future:
            return
        if not self._current_for(op, trusted):
            self._archiving = None
            self._bind_rejection(op, _record(op, Receipt("withdrawn")), Receipt("withdrawn"))
            self._complete(future, Receipt("withdrawn"))
            return
        current = self._app.scheduler_service
        if (current is not original_service or (current is not None and current._host_generation != generation)
                or bool(self._app.config.get("scheduler_enabled", False)) != switch):
            self._archiving = None
            self._bind_rejection(op, _record(op, Receipt("service_disabled")), Receipt("service_disabled"))
            self._complete(future, Receipt("service_disabled"))
            return
        if marker is None:
            self._archiving = None
            result = Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)
            row = _record(op, result)
            self._durable[op.key] = row
            try:
                archive = self._store().receipt_archive
                marker = archive.append(document.archive_marker, {op.key: row})
                self._store().save_tasks(document.value, host_receipts=document.host_receipts, archive_marker=marker)
                self._durable_archive[op.key] = (archive, marker)
            except Exception:  # noqa: BLE001 - process-local K/D binding remains available
                self._durable_archive[op.key] = (self._store().receipt_archive, document.archive_marker)
            self._complete(future, result)
            return
        try:
            if self._store().task_signature() == document.signature:
                service = self._writer()
                if service is not None and service._publish_host_archive(document, old, marker) is not None:
                    self._archive_resume.emit((op, service, switch, service._host_generation, trusted), future)
                    return
        except Exception:  # noqa: BLE001 - never admit on an uncertain archive publish
            log.exception("无法发布定时操作归档")
        self._archiving = None
        self._complete(future, Receipt("task_failed", code=model.REJECT_STORE_BLOCKED))

    def _resume_archive(self, work, future) -> None:
        if self._archiving is not future:
            return
        self._archiving = None
        op, service, switch, generation, trusted = work
        if not self._current_for(op, trusted):
            self._bind_rejection(op, _record(op, Receipt("withdrawn")), Receipt("withdrawn"))
            self._complete(future, Receipt("withdrawn"))
            return
        if (self._app.scheduler_service is not service or service._host_generation != generation
                or bool(self._app.config.get("scheduler_enabled", False)) != switch):
            self._complete(future, Receipt("service_disabled"))
            return
        self._run_admission(op, future, verify=False, trusted=trusted, archived_once=True)

    def _record_proposal_rejection(self, op, doc, result):
        row = _record(op, result)
        self._durable[op.key] = row
        self._persist(op, doc, result)
        return result

    def _persist_result(self, op, doc, result):
        row = _record(op, result)
        if self._persist(op, doc, result):
            self._durable[op.key] = row
            return result
        self._durable[op.key] = row
        self._durable_archive[op.key] = (self._store().receipt_archive, doc.archive_marker)
        return Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)

    def _bind_rejection(self, op, row, result):
        if result.status in _RETRYABLE_REJECTIONS:
            return result
        previous = self._durable.get(op.key)
        if previous is not None:
            return Receipt("conflict") if previous.get("digest") != op.digest else _receipt(previous, op.digest)
        archived = self._archive_lookup(op, self._document()) if op.verb != "list" else None
        if archived is not None and archived.digest is not None:
            return self._archived(archived.digest, op.digest)
        self._durable[op.key] = row
        document = self._document()
        try:
            archive = self._store().receipt_archive
            marker = archive.append(document.archive_marker, {op.key: row})
            self._store().save_tasks(document.value, host_receipts=document.host_receipts, archive_marker=marker)
            self._durable_archive[op.key] = (archive, marker)
        except Exception:  # noqa: BLE001 - durable archive or process-lifetime K/D binding
            self._durable_archive[op.key] = (self._store().receipt_archive, document.archive_marker)
            self._persist(op, document, result)
        return result

    def _archive_lookup(self, op, doc):
        return self._store().receipt_archive.lookup(
            doc.archive_marker, missing_document=doc.status == "missing", key=op.key,
            intent=op.intent, turn=op.context.turn_key(), full=doc.host_receipts,
        )

    @staticmethod
    def _archived(digest, requested):
        return Receipt("conflict" if digest is not None and digest != requested else "outcome_unknown")

    def _join(self, item: _Pending, op: _Operation, future: Future[Receipt], *, trusted: bool) -> Receipt | None:
        waiters = item.waiters.setdefault(op.key, [])
        if len(waiters) >= model.MAX_TASKS:
            return Receipt("busy")
        if not trusted and not self._current(op):
            return Receipt("withdrawn")
        waiter = _Waiter(future, op.context.still_current, op.context.admission_ticket,
                         op.context.deadline, trusted)
        waiters.append(waiter)
        ticket = op.context.admission_ticket
        if ticket is not None:
            ticket.bind_revocation(lambda: self._ticket_revoked_signal.emit(item, waiter))
        item.digests[op.key] = op.digest
        return None

    def _ticket_revoked(self, item: _Pending, waiter: _Waiter) -> None:
        future = waiter.future
        if QThread.currentThread() is not self.thread():
            self._ticket_revoked_signal.emit(item, waiter)
            return
        if future.done():
            return
        if self._pending is item:
            for key, values in tuple(item.waiters.items()):
                if waiter in values:
                    values.remove(waiter)
                    if not values:
                        item.waiters.pop(key, None)
                    break
            if item.op.key not in item.waiters:
                self._resolve(item, "withdrawn")
        if not future.done():
            future.set_result(Receipt("withdrawn"))

    def _current_task_state(self, task_id):
        if not task_id:
            return "not_applicable"
        service = self._app.scheduler_service
        if service is None or service.degraded:
            return "unavailable"
        task = service.task_by_id(task_id)
        if task is None:
            return "unavailable"
        if task["state"] == model.STATE_CANCELLED:
            return "cancelled"
        if task["state"] == model.STATE_FINISHED:
            return "finished"
        if task["state"] == model.STATE_PAUSED:
            return "paused"
        if not service.is_enabled():
            return "service_disabled"
        return "scheduled" if task["state"] == model.STATE_ENABLED else "unavailable"

    def _list(self, context: HostContext, tasks: list[dict], *, scope="workspace") -> Receipt:
        rows = []
        service = self._app.scheduler_service
        tz = service._tz if service is not None else None
        now = self._clock()
        enabled = bool(self._app.config.get("scheduler_enabled", False))
        for task in reversed(tasks):
            if not _owned(task, context, scope=scope) or task.get("state") == model.STATE_CANCELLED:
                continue
            if len(rows) == _LIST_LIMIT:
                return Receipt("listed", tasks=tuple(rows), truncated=True)
            next_at = ""
            kind = "remember" if task["action"]["class"] == model.ACTION_HARNESS_MEMORY else "notify"
            state = task["state"]
            if state == model.STATE_ENABLED and not enabled:
                state = "service_disabled"
            if state == model.STATE_ENABLED:
                due = timeline.next_planned_after(task, now, tz=tz)
                next_at = timeline.localize(due, tz).isoformat() if due is not None else ""
            rows.append(TaskSummary(task["task_id"], task["title"], kind, state, next_at))
        return Receipt("listed", tasks=tuple(rows))

    def _waiter_current(self, waiter: _Waiter, *, allow_expired=False) -> bool:
        if not allow_expired and self._clock() >= waiter.deadline:
            return False
        if waiter.ticket is not None and not waiter.ticket.current():
            return False
        if waiter.current is None:
            return waiter.trusted
        try:
            return bool(waiter.current())
        except Exception:  # noqa: BLE001 - a broken ticket is not current
            return False

    def _current_for(self, op: _Operation, trusted: bool) -> bool:
        if self._clock() >= op.context.deadline:
            return False
        if op.context.admission_ticket is not None and not op.context.admission_ticket.current():
            return False
        if op.context.still_current is None:
            return trusted
        try:
            return bool(op.context.still_current())
        except Exception:  # noqa: BLE001 - a broken ticket is not current
            return False

    def _current(self, op: _Operation) -> bool:
        if self._clock() >= op.context.deadline:
            return False
        try:
            return op.context.still_current is not None and bool(op.context.still_current())
        except Exception:  # noqa: BLE001 - transport failure revokes the ticket
            return False

    def _surface(self, service) -> bool:
        from .runtime import host_surface_available

        return host_surface_available(self._app) and (service is None or not service._suspended)

    def _writer(self):
        service = self._app._ensure_scheduler_service()
        if service is not None:
            service.host_invalidate = self.withdraw
        return service

    def _persist(self, op: _Operation, doc, result: Receipt, *, counts_confirmation=False) -> bool:
        row = _record(op, result, counts_confirmation=counts_confirmation)
        service = self._writer()
        if service is not None:
            if service._save_host_receipt(doc, {op.key: row}):
                return True
        if len(self._volatile) < _VOLATILE_LIMIT or op.key in self._volatile:
            self._volatile[op.key] = row if result.status != "pending" else _record(
                op, Receipt("task_failed", code=model.REJECT_STORE_BLOCKED),
            )
        return False

    def _propose(self, op: _Operation, future: Future[Receipt], doc, archived_confirms: int,
                 *, trusted: bool) -> Receipt | None:
        from .service import memory_credential_reject_code

        task = None
        if op.verb == "cancel":
            task = next((task for task in doc.value if task.get("task_id") == op.value
                         and _any_owned(task, op.context) and task.get("state") in _ACTIVE), None)
            if task is None:
                return self._record_proposal_rejection(op, doc, Receipt("not_found"))
        else:
            found = next((task for task in doc.value if _owned(task, op.context, scope=op.scope)
                          and task.get("host_equivalent") == op.equivalent
                          and task.get("state") in _ACTIVE), None)
            if found is not None:
                return self._persist_result(op, doc, Receipt("candidate", task_id=found["task_id"]))
        if not self._surface(self._app.scheduler_service):
            return self._bind_rejection(op, _record(op, Receipt("no_surface")), Receipt("no_surface"))
        service = self._app.scheduler_service
        tz = service._tz if service is not None else None
        anchor = self._clock().replace(microsecond=0)
        first_at = ""
        if isinstance(op.value, _Create):
            args = op.value
            task, code = model.build_task(args.draft(op.context), now=anchor, existing=doc.value,
                                          tz=tz, harness_memory=args.action == "remember")
            if code:
                result = Receipt("invalid", code=code)
                return self._bind_rejection(op, _record(op, result), result)
            if code := memory_credential_reject_code(task):
                result = Receipt("invalid", code=code)
                return self._bind_rejection(op, _record(op, result), result)
            task.update(host_owner=op.context.owner(scope=args.scope), host_equivalent=op.equivalent,
                        host_source={"session_id": op.context.session_id, "branch_id": op.context.branch_id,
                                     "turn_id": op.context.turn_id, "operation_id": op.context.operation_id,
                                     "text_digest": _digest(args.text)})
            if op.context.receipt_token and args.scope == "workspace":
                task["host_receipt_token"] = op.context.receipt_token
            due = timeline.next_planned_after(task, anchor, tz=tz)
            if due is None:
                result = Receipt("invalid")
                return self._bind_rejection(op, _record(op, result), result)
            first_at = due.isoformat()
        service = self._writer()
        if service is None:
            return self._bind_rejection(op, _record(op, Receipt("service_unavailable")),
                                        Receipt("service_unavailable"))
        enable = op.verb == "create" and not service.is_enabled()
        card = (service.build_card(task, now=anchor) if first_at else cancel_card(task, future_only=True))
        turn = op.context.turn_key()
        if archived_confirms + sum(row.get("confirmation_turn") == turn for row in doc.host_receipts.values()) >= (
            model.MAX_SCHEDULE_CONFIRMS_PER_TURN
        ):
            return Receipt("limit_exceeded")
        deadline = op.context.deadline if not first_at else min(op.context.deadline, due)
        remaining = (deadline - self._clock()).total_seconds()
        if remaining <= 0 or not self._current_for(op, trusted):
            return Receipt("expired")
        confirmer = service._confirmed_by
        if not isinstance(confirmer, QtScheduleConfirm) or not self._surface(service):
            return self._bind_rejection(op, _record(op, Receipt("no_surface")), Receipt("no_surface"))
        if not self._persist(op, doc, Receipt("pending"), counts_confirmation=True):
            return Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)
        remaining = (deadline - self._clock()).total_seconds()
        if remaining <= 0 or not self._current_for(op, trusted) or not self._surface(service):
            result = Receipt("expired" if remaining <= 0 else "no_surface")
            self._bind_rejection(op, _record(op, result), result)
            return result
        card.update(enable_service=enable, timeout_s=min(model.SCHEDULE_CONFIRM_TIMEOUT_S, remaining))
        item = _Pending(op, dict(task), anchor, service, service._host_generation, enable, first_at)
        item.trusted = trusted
        self._join(item, op, future, trusted=trusted)
        self._pending = item
        try:
            item.card_token = confirmer.present(card, lambda decision: self._post_decision(item, decision))
        except Exception:  # noqa: BLE001 - failed presentation is terminal, never a late retry
            log.exception("定时宿主确认卡不可用")
            self._pending = None
            result = Receipt("no_surface")
            self._bind_rejection(op, _record(op, result), result)
            return result
        return None

    def _post_decision(self, item: _Pending, decision: str) -> None:
        if not self._closed and self._pending is item:
            if self._clock() >= item.op.context.deadline:
                decision = "expired"
            if decision == "allow":
                revoked = [waiter for values in item.waiters.values() for waiter in values
                           if not self._waiter_current(waiter)]
                for waiter in revoked:
                    item.waiters[next(key for key, values in item.waiters.items() if waiter in values)].remove(waiter)
                    if not waiter.future.done():
                        waiter.future.set_result(Receipt("withdrawn"))
                item.waiters = {key: values for key, values in item.waiters.items() if values}
                if not item.waiters or not item.waiters.get(item.op.key):
                    self._resolve(item, "withdrawn")
                    return
            self._decided.emit(item, decision)

    def shutdown(self) -> None:
        """Seal admission and settle requests before the application closes its windows."""
        with self._admission_lock:
            if self._closed:
                return
            self._closed = True
            unadmitted = tuple(self._unadmitted)
            self._unadmitted.clear()
        archiving, self._archiving = self._archiving, None
        if archiving is not None:
            self._complete(archiving, Receipt("withdrawn"))
        self.withdraw("withdrawn")
        for future in unadmitted:
            if future.set_running_or_notify_cancel():
                future.set_result(Receipt("withdrawn"))

    def withdraw(self, reason: str) -> None:
        item = self._pending
        if item is not None:
            self._resolve(item, reason)

    def _claim_waiters(self, item: _Pending):
        live = {key: [waiter for waiter in waiters if self._waiter_current(waiter)]
                for key, waiters in item.waiters.items()}
        claimed = AdmissionTicket.claim_group(
            {waiter.ticket for waiter in live.get(item.op.key, ())},
            {waiter.ticket for waiters in live.values() for waiter in waiters},
        )
        for key, waiters in tuple(item.waiters.items()):
            winners = [waiter for waiter in live[key] if waiter.ticket in claimed]
            if winners:
                item.waiters[key] = winners
            else:
                del item.waiters[key]
            for waiter in waiters:
                if waiter not in winners and not waiter.future.done():
                    waiter.future.set_result(Receipt("withdrawn"))
        return claimed

    def _prepare_settlement(self, item: _Pending, decision: str) -> Receipt | Callable[[], Receipt]:
        op = item.op
        if decision == "expired":
            return Receipt("expired")
        if not any(self._waiter_current(waiter) for waiters in item.waiters.values() for waiter in waiters):
            return Receipt("withdrawn")
        if decision != "allow":
            return Receipt({"deny": "denied", "expired": "expired", "no_surface": "no_surface",
                            "service_disabled": "service_disabled"}.get(decision, "withdrawn"))
        if self._clock() >= op.context.deadline or (item.first_at and self._clock() >= datetime.fromisoformat(item.first_at)):
            return Receipt("expired")
        if not op.context.write_allowed:
            return Receipt("withdrawn")
        service = self._app.scheduler_service
        if service is not item.service or service._host_generation != item.generation:
            return Receipt("service_disabled")
        if not any(self._waiter_current(waiter)
                   for values in item.waiters.values() for waiter in values):
            return Receipt("withdrawn")
        if not self._surface(service):
            return Receipt("no_surface")
        doc = self._document()
        if not service._load_host_writer(doc):
            return Receipt("outcome_unknown")
        try:
            self._archive_lookup(op, doc)
        except ArchiveUnavailable:
            return Receipt("outcome_unknown", code="receipt_archive_unavailable")
        if op.verb == "cancel":
            current = service.task_by_id(item.task["task_id"])
            if cancellation_version(current) != cancellation_version(item.task):
                return Receipt("not_found")
            result = Receipt("cancelled", task_id=item.task["task_id"])
            source = CancelSource(op.context.session_id, op.context.branch_id,
                                  op.context.turn_id, op.context.operation_id, op.delivery_proof)

            def cancel():
                changed = service._cancel_task(result.task_id, withdraw=False, receipt=self._rows(item, result), source=source)
                return result if changed else Receipt("task_failed", code=model.REJECT_STORE_BLOCKED)

            return cancel
        enable = not service.is_enabled()
        if enable and not item.enable:
            return Receipt("service_disabled")
        first_at = datetime.fromisoformat(item.first_at)
        if self._clock() >= first_at:
            return Receipt("expired")
        if not self._surface(service):
            return Receipt("no_surface")

        def create():
            if enable and not set_scheduler_enabled(self._app.config, True, lambda: service, require_save=True):
                return Receipt("enable_failed")
            if not service.started or self._clock() >= first_at:
                return Receipt("task_failed", code="not_started" if not service.started else "expired",
                               enabled_changed=enable)
            if not self._surface(service):
                return Receipt("no_surface", enabled_changed=enable)
            result = Receipt("created", task_id=item.task["task_id"], next_at=item.first_at,
                             enabled_changed=enable)
            if item.task.get("host_receipt_token"):
                initial = publication(item.task, "created", self._clock(), planned=timeline.format_iso_utc(datetime.fromisoformat(item.first_at)))
                item.task["receipt_outbox"] = [initial]
                if item.task["action"]["class"] == model.ACTION_HARNESS_MEMORY:
                    item.task["memory_binding_event"] = initial["receipt"]
            _task, code = service._commit_create(item.task, item.anchor, receipt=self._rows(item, result))
            return Receipt("task_failed", code=code, enabled_changed=enable) if code else result

        return create

    @staticmethod
    def _rows(item: _Pending, result: Receipt) -> dict[str, dict]:
        row = _record(item.op, result)
        return {key: row | {"digest": item.digests[key], "confirmation_turn": (
            item.op.context.turn_key() if key == item.op.key else ""
        )} for key in item.waiters}

    def _record_item_rejections(self, item: _Pending, decision: str) -> None:
        statuses = {"deny": "denied", "expired": "expired", "no_surface": "no_surface",
                    "service_disabled": "service_disabled", "withdrawn": "withdrawn"}
        for waiters in item.waiters.values():
            for waiter in waiters:
                if waiter.trusted or not self._waiter_current(waiter):
                    continue
                result = Receipt(statuses.get(decision, "withdrawn"))
                row = _record(item.op, result)
                self._durable[item.op.key] = row
                item.digests[item.op.key] = item.op.digest
                self._persist(item.op, self._document(), result)

    def _resolve(self, item: _Pending, decision: str) -> None:
        if self._pending is not item:
            return
        if decision not in {"allow", "withdrawn"}:
            self._record_item_rejections(item, decision)
        expired = decision == "expired"
        all_waiters = [waiter for waiters in item.waiters.values() for waiter in waiters]
        active_waiters = [waiter for waiter in all_waiters if self._waiter_current(waiter, allow_expired=expired)]
        owner_waiters = item.waiters.get(item.op.key, ())
        owner_current = any(waiter in active_waiters for waiter in owner_waiters)
        if not owner_current:
            active_waiters = []
        for waiter in all_waiters:
            if waiter not in active_waiters and not waiter.future.done():
                waiter.future.set_result(Receipt("withdrawn"))
        if not active_waiters:
            self._pending = None
            self._close_card(item)
            return
        item.waiters = {key: [waiter for waiter in waiters if waiter in active_waiters]
                        for key, waiters in item.waiters.items()}
        item.waiters = {key: waiters for key, waiters in item.waiters.items() if waiters}
        claimed = set()
        result = Receipt("outcome_unknown")
        try:
            if decision in {"service_disabled", "no_surface", "withdrawn"}:
                self._close_card(item)
            prepared = self._prepare_settlement(item, decision)
            if callable(prepared):
                claimed = self._claim_waiters(item)
                result = prepared() if claimed else Receipt("withdrawn")
            else:
                result = prepared
            if result.status not in {"created", "cancelled", "outcome_unknown", "withdrawn"}:
                rows = self._rows(item, result)
                self._durable.update(rows)
                if not item.service._save_host_receipt(self._document(), rows):
                    for key, row in rows.items():
                        if len(self._volatile) < _VOLATILE_LIMIT or key in self._volatile:
                            self._volatile[key] = row
        except Exception:  # noqa: BLE001 - never retry a possibly committed operation
            log.exception("定时宿主确认提交失败")
            result = Receipt("outcome_unknown")
        finally:
            if claimed:
                AdmissionTicket.finish_group(claimed, committed=result.status in {"created", "cancelled"})
        for waiters in item.waiters.values():
            for waiter in waiters:
                if not waiter.future.done():
                    waiter.future.set_result(result if waiter.ticket in claimed
                                             or self._waiter_current(waiter, allow_expired=result.status == "expired")
                                             else Receipt("withdrawn"))
        item.waiters.clear()
        self._pending = None

    def _close_card(self, item: _Pending) -> None:
        """按 token 让确认面关掉这一次的卡；卡已经不在就让它自己留一句。

        卡属于确认面（GUI 线程侧 `_dialogs`），这里只有 token：**不**在本地留 QDialog，
        也就不存在"最后一次释放落在谁手上"的问题。
        """
        token = item.card_token
        item.card_token = 0
        if not token:
            return
        confirmer = item.service._confirmed_by
        if isinstance(confirmer, QtScheduleConfirm):
            confirmer.close(token)
