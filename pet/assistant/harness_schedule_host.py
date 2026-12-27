"""scheduleHost 桥：一个有界的线程池，加上每个被接纳请求自带的一格回包预留。

请求被收案时拿走一格预留，直到回执发出（或请求失效）才还回去——所以一张回执永远不必
和其他 operation 的回包线程抢位置。池子里有一格不发给任何 operation：`busy` 这类确定
拒绝必须在「所有被接纳的 operation 都在回包」时也拿得到线程。
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, replace
from threading import Event, Lock
from time import monotonic
from weakref import WeakKeyDictionary, ref

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from ..harness_client.errors import HarnessClientError
from ..harness_client.schedule_host import FEATURE
from ..scheduler.host_operations import HostContext, HostOperations, Receipt
from ..services.scheduler import assembly_for
from . import live_panels, session
from .harness_schedule_memory import product_identity
from .schedule_host_wiring import refuse_unbound

log = logging.getLogger(__name__)
_MAX_UNCERTAIN = 256
_MAX_WORKERS = 8
_REFUSAL_SEATS = 1
_MAX_REPLY_RESERVATIONS = _MAX_WORKERS - _REFUSAL_SEATS


class _RefusalBinding:
    def __init__(self, turn):
        self.owner = ref(turn)
        self.bridge = self

    def withdraw(self):
        if (turn := self.owner()) is not None:
            turn.client.revoke_schedule_owner(turn)

    def retire(self, _binding):
        self.withdraw()

    def forward(self, client, request):
        refuse_unbound(client, request)


def bind_turn(assistant, turn, *, write_allowed):
    hello = getattr(turn.client, "hello", None)
    if hello is None or FEATURE not in hello.features_accepted:
        return None
    assistant._schedule_turn = ref(turn)
    if hello.instance_facts is None:
        return _RefusalBinding(turn)
    # 没有工作区也要绑：这一档能服务的只有 `scope=global` 的纯提醒（`_create` 只放行
    # notify），写记忆仍然要一个真工作区，由 `_parse` 用 `workspace_required` 明确拒绝。
    payload = turn.submission.payload
    if payload.get("sourceKind") != "ui" or payload.get("intentKind", "user_message") != "user_message":
        # 不是用户回合：这一轮仍要登记，好让引擎收到的定向帧得到一句明确的 invalid，
        # 而不是因为连接上没有 owner 被静默吃掉。
        return _RefusalBinding(turn)
    # 续作回合（`goalContinuation` / `budgetTopUp`）没有本轮原话，但它仍是这一轮的宿主
    # 服务对象：能绑就绑真实 binding，绑不上才走 `_RefusalBinding` 的明确 invalid
    # receipt。不要因为缺 `originalUserText` 就提前弃权——那会把"能回答的请求"变成
    # 没有回执的定向帧。
    qt = QApplication.instance()
    app = assembly_for(assistant.config)
    if qt is None or not qt.thread().isCurrentThread() or app is None:
        return _RefusalBinding(turn)
    for panel in tuple(live_panels._PANELS):
        lane = getattr(panel, "_harness_lane", None)
        if getattr(lane, "_assistant", None) is assistant and isValid(panel):
            break
    else:
        return _RefusalBinding(turn)
    if getattr(panel, "_release_committed", False) or lane._closed:
        return _RefusalBinding(turn)
    bridge = getattr(app, "_schedule_host_bridge", None)
    if bridge is None:
        bridge = app._schedule_host_bridge = _Bridge(app)
    if bridge._stopping.is_set():
        return _RefusalBinding(turn)
    bridge._ready(turn.client)
    return _Binding(bridge, turn, panel, write_allowed and payload.get("planMode") is not True)


def _scope(client):
    facts = client.hello.instance_facts
    return facts.profile_id, facts.backend_id, facts.store_root, facts.workspace_id


class _Binding(QObject):
    def __init__(self, bridge, turn, panel, write_allowed):
        super().__init__(panel)
        self.bridge = bridge
        self.owner = ref(turn)
        self.panel = ref(panel)
        self.panel_session = panel._current_session_id()
        self.write_allowed = write_allowed
        panel.destroyed.connect(self.withdraw)

    def forward(self, client, request):
        if not self.bridge._post("requested", client, request, self):
            refuse_unbound(client, request)

    def current(self):
        panel = self.panel()
        return (panel is not None and isValid(panel) and not getattr(panel, "_release_committed", False)
                and panel._current_session_id() == self.panel_session)

    def withdraw(self):
        turn = self.owner()
        if turn is not None:
            turn.client.revoke_schedule_owner(turn)


class _Seat:
    """这个桥的一格线程。`release` 把一个份额还回去，且只还一次。"""

    __slots__ = ("_capacity", "_held")

    def __init__(self, capacity: "_Capacity") -> None:
        self._capacity = capacity
        self._held = True

    def release(self) -> bool:
        if not self._held:
            return False
        self._held = False
        self._capacity._thread_ended()
        return True


class _ReplyLease:
    """一个被接纳 operation 的回包票：让它把回执发在自己的一格线程上。

    收案时拿走，回执发出（或请求失效）时还回去。计数的那张来自预留池；`counted=False`
    那一张是留给拒绝回执的单格，不占池子。
    """

    __slots__ = ("_capacity", "_counted", "_lock", "_released")

    def __init__(self, capacity: "_Capacity", *, counted: bool) -> None:
        self._capacity = capacity
        self._counted = counted
        self._lock = Lock()
        self._released = False

    def release(self) -> bool:
        with self._lock:
            if self._released:
                return False
            self._released = True
        if self._counted:
            self._capacity._lease_ended()
        return True


class _Capacity:
    """桥的有界线程与拥有它们的回包预留。

    一张预留同时最多占一格线程——先是工作区校验，随后是回包——所以 `_MAX_WORKERS` 依旧
    是这座桥任何时刻的线程上限：工作份额交还之后，同一格接着跑这张 operation 的回执。
    一格刻意留在预留池之外，拒绝回执才有线程可用。
    """

    def __init__(self, limit: int = _MAX_WORKERS, reservations: int = _MAX_REPLY_RESERVATIONS) -> None:
        self._lock = Lock()
        self._limit = limit
        self._reservations = reservations
        self._held = 0
        self._threads = 0

    def grant(self):
        with self._lock:
            if self._held >= self._reservations:
                return None
            self._held += 1
        return _ReplyLease(self, counted=True)

    def refusal(self):
        return _ReplyLease(self, counted=False)

    def seat(self):
        with self._lock:
            if self._threads >= self._limit:
                return None
            self._threads += 1
        return _Seat(self)

    def _thread_ended(self) -> None:
        with self._lock:
            if self._threads:
                self._threads -= 1

    def _lease_ended(self) -> None:
        with self._lock:
            if self._held:
                self._held -= 1


@dataclass
class _Unconfirmed:
    generation: int
    previous: object
    context: HostContext
    verb: str
    args: dict
    attempt: int = 0
    receipt: Receipt | None = None
    checking: bool = False


class _Bridge(QObject):
    requested = Signal(object, object, object)
    ready = Signal(object)
    uncertain = Signal(object, object, str, object, str)
    memory_checked = Signal(object, str)
    _retired = Signal(object)
    _disconnected = Signal(object)
    _verified = Signal(object, object, object)

    def __init__(self, app):
        super().__init__()
        self._ops = HostOperations.for_app(app)
        self._product_id = product_identity(app.config)
        self._connections = {}
        self._dead = WeakKeyDictionary()
        self._overflow_count = 0
        self._overflow_latest = None
        self._unconfirmed = {}
        self._capacity = _Capacity()
        self._lifecycle = Lock()
        self._stopping = Event()
        self._workers = {}
        queued = Qt.ConnectionType.QueuedConnection
        self.requested.connect(self._dispatch, queued)
        self.ready.connect(self._ready, queued)
        self.uncertain.connect(self._remember, queued)
        self.memory_checked.connect(self._admit, queued)
        self._retired.connect(self._delete_binding, queued)
        self._disconnected.connect(self._disconnect, queued)
        self._verified.connect(self._note_verification, queued)

    def _post(self, name, *args):
        with self._lifecycle:
            if self._stopping.is_set() or not isValid(self):
                return False
            getattr(self, name).emit(*args)
            return True

    def shutdown(self, *, timeout=2.0):
        started = monotonic()
        with self._lifecycle:
            self._stopping.set()
            workers = dict(self._workers)
        deadline = started + timeout
        for client in {client for client in workers.values() if client is not None}:
            client.cancel_schedule_io()
        self._ops.shutdown()
        for worker in workers:
            worker.join(max(0, deadline - monotonic()))
        with self._lifecycle:
            self._workers = {worker: client for worker, client in workers.items() if worker.is_alive()}
        remaining = [(worker.name, worker.native_id) for worker in self._workers]
        elapsed = (monotonic() - started) * 1000
        if remaining:
            log.warning("定时宿主收口超时：%.1f ms，仍在运行 %s", elapsed, remaining)
        else:
            log.debug("定时宿主已收割 %d 个线程：%.1f ms", len(workers), elapsed)

    def retire(self, binding):
        """把绑定交回 GUI 退役（`_delete_binding` 按 `_retired` 保证只删一次）。

        桥已经封口就不再投递：那一刻面板本身正在销毁，绑定随它一起走。
        """
        self._post("_retired", binding)

    @staticmethod
    def _delete_binding(binding):
        if isValid(binding) and not getattr(binding, "_retired", False):
            binding._retired = True
            binding.deleteLater()

    def _dispatch(self, client, request, binding):
        if not client.schedule_host_is_current(request):
            return
        if self._stopping.is_set() or not isValid(binding) or not binding.current():
            refuse_unbound(client, request)
            return
        lease = self._capacity.grant()
        if lease is None:
            self._refuse(client, request)
            return
        try:
            self._accept(client, request, binding, lease)
        except Exception:  # noqa: BLE001 - 收案途中抛出去就等于永久吃掉一格回包预留
            log.exception("定时宿主请求无法收案：%s", request.correlation_id)
            lease.release()

    def _accept(self, client, request, binding, lease):
        route = request.identity
        context = HostContext(
            character=session.character_id(), profile_id=route.profile_id, backend_id=route.backend_id,
            product_id=self._product_id, store_id=client.hello.instance_facts.store_root,
            workspace_id=request.workspace_id, session_id=route.session_id, branch_id=route.branch_id,
            turn_id=request.turn_id, operation_id=request.operation_id, deadline=request.deadline,
            write_allowed=binding.write_allowed,
            still_current=lambda: client.schedule_host_is_current(request) and binding.current(),
            admission_ticket=request.admission_ticket, receipt_token=request.receipt_token,
        )
        args = request.host_arguments()
        operation = client, request, context, args, lease
        if (request.verb == "create" and args.get("action") == "remember" and context.write_allowed
                and context.has_workspace()):
            if not self._start("assistant-schedule-workspace", lambda seat: self._check_memory(operation, seat)):
                self._admit(operation, "busy")
        else:
            self._admit(operation, "")

    def _refuse(self, client, request) -> None:
        """拒绝回执走留出来的那一格：它不占任何 operation 的预留。"""
        log.warning("定时回包预留已满：%s 按 busy 拒绝", request.correlation_id)
        self._respond((client, request, None, None, self._capacity.refusal()), Receipt("busy"))

    def _check_memory(self, operation, seat) -> None:
        reason = "busy"
        try:
            from .workspace_registry import entry_for_path, read_execution_document

            client, request, _context, _args, _lease = operation
            facts = client.hello.instance_facts
            entry = entry_for_path(read_execution_document(facts.store_root), facts.workspace_root)
            reason = "" if entry is not None and entry.workspace_id == request.workspace_id else "workspace_not_registered"
        except Exception:  # noqa: BLE001 - 校验失败就如实按可重试拒绝，不留一条没有回执的请求
            log.exception("定时记忆工作区校验失败")
        seat.release()   # 工作份额先交还，GUI 侧的准入与回包才有位置
        if not self._post("memory_checked", operation, reason):
            operation[-1].release()

    def _admit(self, operation, reason):
        client, request, context, args, lease = operation
        if self._stopping.is_set() or not client.schedule_host_is_current(request):
            lease.release()      # 请求失效也是这张票的终点
            return
        if reason:
            receipt = Receipt("busy") if reason == "busy" else Receipt("invalid", code=reason)
            self._respond(operation, receipt)
            return
        future = self._ops.submit_transport(context, request.verb, args)
        future.add_done_callback(lambda done: self._respond(operation, done.result()))

    def _start(self, name, work, *, client=None):
        """在有界容量里起一条短命线程，`work(seat)` 拿到自己那一格；没有空格就 False。"""
        from ..scheduler.actions import _spawn

        def run():
            try:
                work(seat)
            except Exception:  # noqa: BLE001 - 工作线程出错也必须把份额还回去
                log.exception("定时宿主工作线程异常：%s", name)
            finally:
                seat.release()

        with self._lifecycle:
            if self._stopping.is_set():
                return False
            self._workers = {worker: owner for worker, owner in self._workers.items() if worker.is_alive()}
            seat = self._capacity.seat()
            if seat is None:
                return False
            try:
                self._workers[_spawn(name, run)] = client
            except (RuntimeError, OSError):
                seat.release()
                log.exception("定时宿主无法启动工作线程：%s", name)
                return False
        return True

    def _respond(self, operation, receipt: Receipt):
        client, request, context, args, lease = operation
        wire = asdict(receipt)
        del wire["current_state"]
        committed_or_unclear = receipt.status in {"created", "cancelled", "outcome_unknown"}

        def remember():
            if committed_or_unclear and context is not None:
                lookup = replace(context, still_current=None, admission_ticket=None, receipt_token="")
                self._post("uncertain", client, lookup, request.verb, args, request.correlation_id)

        def send():
            needs_check = True
            try:
                accepted = client.respond_schedule_host(request, wire)
                needs_check = not accepted or receipt.status == "outcome_unknown"
            except (HarnessClientError, OSError) as error:
                log.warning("定时回执未确认：%s（%s）", request.correlation_id, type(error).__name__)
            finally:
                try:
                    if needs_check:
                        remember()
                finally:
                    lease.release()

        if not client.schedule_host_is_current(request):
            remember()
            lease.release()
            return
        if self._start("assistant-schedule-reply", lambda _seat: send(), client=client):
            return
        log.warning("定时回执线程已满：%s 的 %s 回执未送出", request.correlation_id, receipt.status)
        remember()
        lease.release()

    def _observe(self, client):
        if client in self._dead:
            return
        self._dead[client] = False
        bridge = ref(self)

        def disconnected(previous):
            owner = bridge()
            if owner is not None:
                owner._post("_disconnected", previous)

        client.observe_schedule_disconnect(disconnected)

    def _disconnect(self, client):
        if not self._stopping.is_set():
            self._dead[client] = True
            self._verify_ready(_scope(client))

    def _available(self, client) -> bool:
        """核对候选复用连接的可用事实，无需等待 GUI 断链信号。"""
        if client is None or self._dead.get(client):
            return False
        usable = getattr(client, "connection_usable", None)
        if usable is not None:
            return usable
        # Legacy duck-typed adapters expose only failure and explicit close.
        closed = getattr(client, "_closed", None)
        return client.failure is None and (closed is None or not closed.is_set())

    def _candidates(self, scope):
        """这一 scope 下仍可用候选的 generation（弱引用，死掉的当场丢掉）。

        候选**只回答"能不能发起核对"**：核对本身是本地只读（`HostOperations.verify` 读
        本地 store），不经这条连接，所以这里只交出代次，不交出客户端——交出去也没人用。
        """
        known = self._connections.get(scope)
        if not known:
            return []
        usable, generations = [], []
        for connection in known:
            client = connection()
            if not self._available(client):
                continue
            usable.append(connection)
            generations.append(client.schedule_connection_generation)
        if usable:
            self._connections[scope] = usable
        else:
            self._connections.pop(scope, None)
        return generations

    def _remember(self, client, context, verb, args, correlation):
        if self._stopping.is_set():
            return
        scope = _scope(client)
        key = (scope, correlation)
        if key not in self._unconfirmed:
            if len(self._unconfirmed) >= _MAX_UNCERTAIN:
                self._overflow_count += 1
                self._overflow_latest = correlation
                log.warning("定时回执未确认：待核对队列已满（%s）", correlation)
                return
            self._unconfirmed[key] = _Unconfirmed(client.schedule_connection_generation, ref(client), context, verb, args)
        self._observe(client)
        self._verify_ready(scope)

    def _ready(self, client):
        if self._stopping.is_set() or not self._available(client):
            return
        scope = _scope(client)
        known = self._connections.setdefault(scope, [])
        if not any(connection() is client for connection in known):
            known.append(ref(client))
        self._observe(client)
        self._verify_ready(scope)

    def _verify_ready(self, scope):
        """挑一个**严格新于**待核对项、仍然可用的最大 generation 当门槛，然后发起本地核对。

        候选只决定"现在轮到核对了吗"，不决定走哪条连接——核对读的是本地 store。
        只记"最新那一条"时，最新一条一死（哪怕下面还有一条活着且就绪）核对就再没有
        触发点了；所以按 scope 留一份弱引用候选表，每次挑当前可用的最大代次。
        快照在循环外取一次：整段跑在 GUI 线程上，中间不释放事件循环，候选不会变。
        """
        usable = self._candidates(scope)
        if not usable:
            return
        for key, entry in tuple(self._unconfirmed.items()):
            if key[0] != scope or entry.checking:
                continue
            previous = entry.previous()
            if self._available(previous):
                continue
            floor = max(entry.generation, entry.attempt)
            newer = [generation for generation in usable if generation > floor]
            if not newer:
                continue
            generation = max(newer)
            entry.attempt = generation
            entry.checking = True
            try:
                future = self._ops.verify(entry.context, entry.verb, entry.args)
            except Exception:  # noqa: BLE001 - retain the unresolved lookup on unexpected failure
                log.exception("定时回执无法发起只读核对：%s", key[1])
                self._note_verification(key, entry, Receipt("outcome_unknown", code="verify_failed"))
                continue
            future.add_done_callback(lambda done, key=key, entry=entry: self._verification_done(key, entry, done))

    def _verification_done(self, key, entry, done):
        try:
            receipt = done.result()
        except Exception:  # noqa: BLE001 - a failed future is still unresolved
            log.exception("定时回执只读核对异常：%s", key[1])
            receipt = Receipt("outcome_unknown", code="verify_failed")
        self._post("_verified", key, entry, receipt)

    def _note_verification(self, key, entry, receipt):
        if self._stopping.is_set() or self._unconfirmed.get(key) is not entry:
            return
        entry.checking = False
        entry.receipt = receipt
        if receipt.status in {"created", "cancelled", "denied", "expired", "not_found"}:
            del self._unconfirmed[key]
        log.info("定时回执只读核对 %s: %s / %s", key[1], receipt.status, receipt.current_state)
        self._verify_ready(key[0])

    def verification_diagnostics(self):
        return {
            "overflow": self._overflow_count,
            "latest_overflow": self._overflow_latest,
            "unresolved": tuple({"correlation": key[1], "checking": entry.checking,
                                 "status": entry.receipt.status if entry.receipt else "awaiting_connection",
                                 "code": entry.receipt.code if entry.receipt else ""}
                                for key, entry in self._unconfirmed.items()),
        }
