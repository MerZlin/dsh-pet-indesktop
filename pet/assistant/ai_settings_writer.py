# -*- coding: utf-8 -*-
"""模型设置文档写盘的存活控制器。

模型页每一次已提交的改动都被捕获成一份完整文档快照，交给这里串行写
`config.patch`。控制器不挂在设置窗/面板下面：窗口销毁后它仍把队列里每一笔
写完、按 CAS 回执推进 revision、在任何回执落地时执行 `mirror_provider`，所以
关窗不会丢掉第二笔已提交的修改，也不会留下与磁盘不一致的启动镜像。

线程纪律与 `ai_settings` 相同：worker 只做 RPC 并把纯数据投回控制器自己的
`ResultPort`（在 GUI 线程收口），控制器不 join worker，也不依赖任何窗口存活的
投递口。
"""
from __future__ import annotations

import copy
import logging
import threading
import uuid
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QObject, Qt, Slot

from . import offthread
from .ai_settings_client import PAGE_MODELS, Draft, SaveResult
from .ai_settings_merge import merge_pending_local_document

log = logging.getLogger(__name__)


def bare_failure(exc: BaseException) -> BaseException:
    """跨线程只带异常本身：清掉 traceback（里面可能挂 worker 帧/闭包）。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            current.__traceback__ = None
        except Exception:  # noqa: BLE001 - 清不掉也不影响把失败原因交回去
            pass
        nested = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        current = nested if isinstance(nested, BaseException) else None
    return exc


@dataclass
class ModelWriteItem:
    ticket: int
    document: dict[str, Any]
    reason: str
    previous_model: str
    force: bool
    client: Any
    owner_id: int
    config: Any = None
    meta: dict[str, Any] = field(default_factory=dict)
    pending_state: dict[str, Any] | None = None


class ModelWriteController(QObject):
    """一份模型设置文档的串行写者；寿命独立于任何设置窗口。"""

    def __init__(self, key: Any) -> None:
        super().__init__(None)
        self.key = key
        self._port = offthread.ResultPort(self)
        self._port.posted.connect(self._on_job_posted, Qt.ConnectionType.QueuedConnection)
        self._queue: deque[ModelWriteItem] = deque()
        self._inflight: ModelWriteItem | None = None
        self._ticket_seq = 0
        self._document: dict[str, Any] | None = None
        self._revision = 0
        self._config: Any = None
        self._listeners: dict[int, weakref.ref] = {}
        self._pending: dict[int, dict[str, Any]] = {}
        self._retained: list[Any] = []
        self._released = False

    # ------------------------------------------------------------ 状态
    def is_busy(self) -> bool:
        return bool(self._inflight is not None or self._queue)

    def has_outstanding(self) -> bool:
        return self.is_busy() or bool(self._pending)

    def register_pending(self, owner, state: dict[str, Any], *, client: Any,
                         config: Any = None, reason: str = "", previous_model: str = "",
                         force: bool = False) -> None:
        owner_id = id(owner)
        if config is not None:
            self._config = config
        self._pending[owner_id] = {
            "state": copy.deepcopy(state),
            "client": client,
            "config": config if config is not None else self._config,
            "reason": str(reason or ""),
            "previous_model": str(previous_model or ""),
            "force": bool(force),
        }

    def clear_pending(self, owner) -> None:
        self._pending.pop(id(owner), None)
        self._release_retained_if_idle()
        self._maybe_release()

    def retain_connection(self, held) -> None:
        if held is not None:
            self._retained.append(held)

    def set_baseline(self, document: dict[str, Any] | None, revision: int) -> bool:
        """重读回执落地时同步盘上基线；有写入在途时不接受（调用方先等收口）。"""
        if self.is_busy():
            log.info("模型写盘控制器在忙：拒绝替换写盘基线 revision=%s", revision)
            return False
        self._document = copy.deepcopy(document) if document is not None else None
        self._revision = int(revision or 0)
        return True

    def rebase(self, document: dict[str, Any] | None, revision: int) -> None:
        """CAS 冲突之后用户选择「以我的为准再存」：基线挪到胜出的 revision。"""
        self._document = copy.deepcopy(document) if document is not None else None
        self._revision = int(revision or 0)

    # ------------------------------------------------------------ 监听者
    def attach(self, window, config: Any = None) -> None:
        if config is not None:
            self._config = config
        owner_id = id(window)
        if owner_id in self._listeners:
            return
        self._listeners[owner_id] = weakref.ref(window)
        controller_ref = weakref.ref(self)

        def _destroyed(*_args, ref=controller_ref, oid=owner_id):
            controller = ref()
            if controller is not None:
                controller._drop(oid)

        try:
            window.destroyed.connect(_destroyed)
        except Exception:  # noqa: BLE001 - 测试替身可能没有 destroyed 信号
            pass

    def _drop(self, owner_id: int) -> None:
        self._listeners.pop(owner_id, None)
        pending = self._pending.pop(owner_id, None)
        if pending is not None:
            self._enqueue_pending(owner_id, pending)
        self._release_retained_if_idle()
        self._maybe_release()

    @staticmethod
    def _alive(listener) -> bool:
        if listener is None:
            return False
        try:
            import shiboken6

            return shiboken6.isValid(listener)
        except Exception:  # noqa: BLE001 - 没有 shiboken6 时按对象仍在处理
            return True

    def _live_listener(self, owner_id: int):
        ref = self._listeners.get(owner_id)
        listener = ref() if ref is not None else None
        if not self._alive(listener):
            self._listeners.pop(owner_id, None)
            return None
        return listener

    def _live_listeners(self) -> list[Any]:
        alive = []
        for owner_id, ref in list(self._listeners.items()):
            listener = ref()
            if not self._alive(listener):
                self._listeners.pop(owner_id, None)
            else:
                alive.append(listener)
        return alive

    def _release_retained_if_idle(self) -> None:
        if not self._retained or self.is_busy() or self._pending:
            return
        held, self._retained = list(self._retained), []
        if not held:
            return

        def release():
            for connection in held:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001 - 后台释放失败只记日志
                    log.warning("设置连接后台释放失败（已忽略）", exc_info=True)

        threading.Thread(target=release, name="assistant-ai-settings-release",
                         daemon=True).start()

    def _maybe_release(self) -> None:
        if self._released or self.is_busy() or self._pending or self._live_listeners():
            return
        self._released = True
        if _WRITERS.get(self.key) is self:
            _WRITERS.pop(self.key, None)
        self.deleteLater()

    # ------------------------------------------------------------ 写入
    def enqueue(self, document: dict[str, Any] | None, *, reason: str, previous_model: str,
                client: Any, owner: Any, force: bool = False,
                config: Any = None, meta: dict[str, Any] | None = None) -> int | None:
        if document is None:
            return None
        if config is not None:
            self._config = config
        snapshot = copy.deepcopy(document)
        last = (self._queue[-1].document if self._queue
                else self._inflight.document if self._inflight is not None
                else self._document)
        if not force and last is not None and snapshot == last:
            return None
        self._ticket_seq += 1
        ticket = self._ticket_seq
        item = ModelWriteItem(
            ticket=ticket, document=snapshot, reason=str(reason or ""),
            previous_model=str(previous_model or ""), force=bool(force), client=client,
            owner_id=id(owner), config=config if config is not None else self._config,
            meta=dict(meta or {}),
        )
        self._queue.append(item)
        if self._inflight is None:
            self._start_next()
        return ticket

    def _enqueue_pending(self, owner_id: int, record: dict[str, Any]) -> int:
        self._ticket_seq += 1
        item = ModelWriteItem(
            ticket=self._ticket_seq, document=None, reason=str(record.get("reason") or ""),
            previous_model=str(record.get("previous_model") or ""), force=True,
            client=record.get("client"), owner_id=owner_id,
            config=record.get("config", self._config),
            pending_state=record.get("state"),
        )
        self._queue.append(item)
        if self._inflight is None:
            self._start_next()
        return item.ticket

    def _start_next(self) -> None:
        if self._inflight is not None or not self._queue:
            return
        item = self._queue.popleft()
        self._inflight = item
        client = item.client
        ticket = item.ticket
        port = self._port.port()
        if item.pending_state is not None:
            def work():
                loaded = client.load(PAGE_MODELS)
                document = merge_pending_local_document(loaded.document, item.pending_state)
                draft = Draft(
                    namespace=PAGE_MODELS, document=document,
                    revision=int(loaded.revision),
                    mutation_id=f"mutation:settings:{uuid.uuid4().hex}")
                return client.save_with_receipt_retry(draft, attempts=2)
        else:
            worker_draft = Draft(
                namespace=PAGE_MODELS, document=copy.deepcopy(item.document),
                revision=int(self._revision),
                mutation_id=f"mutation:settings:{uuid.uuid4().hex}")

            def work():
                return client.save_with_receipt_retry(worker_draft, attempts=2)

        def run():
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - 失败原因必须回显，不许静默
                offthread.deliver(port, (ticket, None, bare_failure(exc)),
                                  what="AI 设置模型写盘")
            else:
                offthread.deliver(port, (ticket, result, None), what="AI 设置模型写盘")

        threading.Thread(target=run, name="assistant-ai-settings-write", daemon=True).start()

    @Slot(object)
    def _on_job_posted(self, payload) -> None:
        try:
            ticket, result, error = payload
        except Exception:  # noqa: BLE001 - 不认识的载荷丢掉并记录
            log.warning("模型写盘控制器收到不认识的后台结局：%r", payload)
            return
        item = self._inflight
        if item is None or item.ticket != ticket:
            log.info("模型写盘回执票据已过期（%s != %s），丢弃", ticket,
                     item.ticket if item is not None else None)
            return
        self._inflight = None
        delivered_error = error
        if error is None and isinstance(result, SaveResult) and result.committed:
            self._document = copy.deepcopy(result.document)
            self._revision = int(result.revision)
            try:
                self._mirror(item.config if item.config is not None else self._config, result.document)
            except Exception as exc:  # noqa: BLE001 - 镜像失败要让窗口/日志看见
                delivered_error = exc
                log.warning("模型写盘已提交但启动镜像没有保存：%s", exc, exc_info=True)
        elif error is None and (result is None or not isinstance(result, SaveResult)):
            delivered_error = RuntimeError("后台保存设置没有返回结果")
        has_more = bool(self._queue)
        if has_more:
            self._start_next()
        self._notify_settled(item, result, delivered_error, has_more)
        if not has_more:
            self._notify_idle()
        self._release_retained_if_idle()
        if not has_more:
            self._maybe_release()

    @staticmethod
    def _mirror(config: Any, document: dict[str, Any]) -> None:
        if config is None:
            return
        from .ai_settings_entry import mirror_provider

        mirror_provider(config, document)

    def _notify_settled(self, item: ModelWriteItem, result, error, has_more: bool) -> None:
        listener = self._live_listener(item.owner_id)
        if listener is None:
            return
        callback = getattr(listener, "_on_writer_settled", None)
        if not callable(callback):
            return
        try:
            callback(item, result, error, has_more)
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001 - 控件回调坏了不能拖垮收口
            log.warning("模型写盘回执交给窗口时失败", exc_info=True)

    def _notify_idle(self) -> None:
        for listener in self._live_listeners():
            callback = getattr(listener, "_on_writer_idle", None)
            if not callable(callback):
                continue
            try:
                callback()
            except RuntimeError:
                pass
            except Exception:  # noqa: BLE001
                log.warning("模型写盘收口通知窗口失败", exc_info=True)


_WRITERS: dict[Any, ModelWriteController] = {}


def _writer_key(config: Any, connection: Any) -> Any:
    directory = getattr(config, "dir", None)
    if directory is not None:
        try:
            return ("config", str(directory.resolve()).casefold())
        except Exception:  # noqa: BLE001 - 退回到路径原文
            return ("config", str(directory).casefold())
    if connection is not None:
        return ("connection", id(connection))
    return ("anonymous", id(config))


def writer_for(config: Any, connection: Any = None) -> ModelWriteController:
    """取（或建）同一配置目标的存活写盘控制器；窗口只 attach，不拥有它。"""
    key = _writer_key(config, connection)
    writer = _WRITERS.get(key)
    if writer is None:
        writer = ModelWriteController(key)
        _WRITERS[key] = writer
    return writer
