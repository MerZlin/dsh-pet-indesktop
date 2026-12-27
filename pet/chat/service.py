from __future__ import annotations
import inspect, logging, threading, uuid, weakref
from typing import Any
from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from .models import ProviderConfig
from . import agent_progress
from .providers import OpenAICompatibleProvider, StreamEvent, failure_reason_text

log = logging.getLogger(__name__)

#: 进程内所有活着的 ``ChatService``（dream 的「无在飞任务」聚合用；弱引用，
#: 不阻止实例被回收，也不改变既有调用方）。
_INSTANCES: "weakref.WeakSet" = weakref.WeakSet()


def shutdown_live_services() -> None:
    for service in list(_INSTANCES):
        if isValid(service):
            try:
                service.shutdown()
            except Exception:
                log.exception("关闭对话服务失败")


def any_inflight() -> bool:
    """进程级「有没有对话回复在飞」（含已 stop、线程仍在校尾的）。

    dream 整理的空闲判定用它回答「记忆是不是正在被生产」（§6.1 的信号 B）。
    查询失败一律按"有在飞"处理——宁可这一轮不整理，也不要撞上正在写的回复。
    """
    try:
        return any(service.has_running_workers() for service in list(_INSTANCES))
    except Exception:  # noqa: BLE001 - 聚合失败不能让调用方崩
        log.warning("对话在飞聚合失败（按有在飞处理）", exc_info=True)
        return True


class _Worker(QThread):
    delta_received=Signal(str); completed=Signal(str); failed=Signal(str); stopped_by_user=Signal()
    # 非正文事件：(kind, text)，kind 为 'reasoning'（思考过程）或 'status'（联网进度）
    activity_received=Signal(str,str)
    def __init__(self,provider,messages,config,cancel):
        super().__init__()
        self.provider=provider; self.messages=messages; self.config=config; self.cancel=cancel; self.parts=[]
        self._responses = []
        self.completed_text: str | None = None
        # 签名反射放在构造侧（GUI 线程）做一次：worker 线程内不做 import/inspect.signature。
        try:
            self._pass_response_holder = 'response_holder' in inspect.signature(provider.stream).parameters
        except (TypeError, ValueError):
            self._pass_response_holder = False
    def cancel_response(self):
        self.cancel.set()
        for resp in list(self._responses):
            try: resp.close()
            except Exception: pass
    def run(self):
        try:
            stream_kwargs = {}
            if self._pass_response_holder:
                stream_kwargs['response_holder'] = self._responses
            for text in self.provider.stream(self.messages,self.config,self.cancel,**stream_kwargs):
                if isinstance(text,StreamEvent):
                    # K5 返工第 7 条：取消之后**仍然交付已经发生的事实**（final=True），
                    # 例如"这一步其实已经做完"。除此之外的进度行与正文一律不再交付。
                    cancelled = self.cancel.is_set()
                    if text.text and (text.final or not cancelled):
                        self.activity_received.emit(text.kind,text.text)
                    if cancelled and not text.final:
                        # 取消之后**不再等新的进度**：立刻收口。否则 worker 会为了下一条
                        # 事件继续阻塞在 provider 里（可能是一次网络读），线程迟迟不退，
                        # 关窗/退出时就是"QThread 运行中被销毁"的经典崩溃面。
                        break
                    continue
                if self.cancel.is_set(): break
                self.parts.append(text); self.delta_received.emit(text)
            if self.cancel.is_set(): self._emit_stopped()
            else:
                result = ''.join(self.parts)
                if result.strip():
                    self.completed_text = result
                    self.completed.emit(result)
                else:
                    self.failed.emit('模型未返回任何内容，请稍后重试或检查模型配置。')
        except Exception as exc:
            if self.cancel.is_set():
                self._emit_stopped()
            else:
                # 失败必须是可查的事实（#452 第 3 点）：界面文案照旧是 `str(exc)`
                # （真实 HTTP 码与服务端原话都在），日志只写服务商 / 异常类型 /
                # 状态码 / 分类——`failure_reason_text` 不回显 URL、Key、请求或
                # 响应正文，脱敏是它存在的理由。
                log.warning(
                    '模型请求失败：provider=%s type=%s status=%s %s',
                    getattr(self.config, 'provider_id', '') or '(unknown)',
                    type(exc).__name__, getattr(exc, 'status', None),
                    failure_reason_text(exc))
                self.failed.emit(str(exc))
    def _emit_stopped(self):
        """用户停下：真报过活儿才补一句「已停下」（v4 播报要如实，且不许装完成）。

        播报是旁路：这一步失败只丢那句话，`stopped_by_user` 照常发。
        """
        try:
            for line in agent_progress.narrator_for_config(self.config).cancelled():
                self.activity_received.emit('status', line)
        except Exception:  # noqa: BLE001 - 播报坏了不许影响停止本身
            log.warning('停下播报渲染失败（已跳过）', exc_info=True)
        self.stopped_by_user.emit()
class ChatService(QObject):
    started=Signal(str); delta=Signal(str,str); finished=Signal(str,str); error=Signal(str,str); stopped=Signal(str)
    # (request_id, kind, text)：kind='reasoning' 思考过程增量 / 'status' 联网检索进度
    activity=Signal(str,str,str)
    discarded=Signal(str)
    # 进程级「回复完成」订阅（灵动岛事件动效等）：AppShell 注册一次，
    # 回调总在 GUI 线程执行（worker→本对象的链路全是 QueuedConnection）。
    # **订阅面是全局的，播不播是本实例的策略**（``broadcast_finished``）：AI 回复朗读
    # 与灵动岛预览都只认这一条广播，助手任务的正文不属于它们（见 ``_finished``）。
    _global_finished_listeners: list = []

    @classmethod
    def register_global_finished(cls, callback):
        if callback not in cls._global_finished_listeners:
            cls._global_finished_listeners.append(callback)

    @classmethod
    def unregister_global_finished(cls, callback):
        if callback in cls._global_finished_listeners:
            cls._global_finished_listeners.remove(callback)

    def __init__(self,provider=None,parent=None,*,broadcast_finished=True):
        super().__init__(parent); self.provider=provider or OpenAICompatibleProvider(); self._request_id=None; self._cancel=None; self._worker=None; self._workers=set()
        #: 9A5a：本回合的事件流水（`ProviderConfig.turn_journal`，没有就是 None）。
        self._turn_journal=None
        self._detached=False
        # 本实例是否参与进程级「回复完成」广播（默认开 = AI 三前端的现状逐字节不变）。
        # 广播的消费者是 AI 回复朗读与灵动岛事件动效/预览，两者都以"这是一条 AI 对话
        # 回复"为前提；助手面板拿到的是同一个 ChatService 实现，它的任务正文不属于
        # 那里（朗读会把任务正文念出来、岛预览会被顶掉），所以助手构造后显式关掉。
        # 只影响广播：本实例的 finished/error/stopped 信号、会话落盘、档 B 提炼照常。
        self._broadcast_finished=bool(broadcast_finished)
        # dream 整理（SPEC-v2c-dream §6.4）：进程级在飞聚合。现状没有实例注册表
        # （widgets / legacy_widgets / quick_chat 各自 new 一个 ChatService），这里
        # 加一个模块级 WeakSet 供 ``any_inflight()`` 汇总；``QThread.isRunning()``
        # 是线程安全的，所以查询不需要额外加锁。
        _INSTANCES.add(self)
        # 档 B 记忆提炼（pet/chat/memory_extract）：前端在构造后挂 hook
        # （(user_text, reply_text, provider, provider_config) -> None），
        # 只有产品接受写入后才调 hook；它只做护栏检查并起后台线程。
        self.memory_extract_hook=None; self._extract_user_text=None; self._extract_config=None
        self._request_acceptance = None
        self._invalidated = False
        self._completion = None
        self._terminal_seen = False
        self._request_memory_hook = None
        self._request_provider = self.provider
        # 退出时先取消并短等在飞 worker，避免 QThread 运行中被销毁导致崩溃
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown_on_qt_exit)

    def _shutdown_on_qt_exit(self) -> None:
        app = QApplication.instance()
        if app is not None and not app.property("petExitManaged"):
            self.shutdown()

    def deliver_completed_for_exit(self) -> None:
        """Deliver an already completed result without pumping unrelated Qt events."""
        worker = self._worker
        if worker is not None and not self._terminal_seen and self._current(self._request_id):
            text = getattr(worker, "completed_text", None)
            if text is not None:
                self._finished(self._request_id, text)

    def shutdown(self) -> bool:
        # QThread 并非 daemon 线程，若在运行中被 Python GC 丢弃会触发 'QThread: Destroyed while running' 崩溃。
        # 因此取消并有界等待后，超时未退出的 worker 仍保留在 self._workers 集合中（不强行 clear/置空），
        # 等其 run() 结束后由 finished 信号自行 discard 回收引用。
        self._note_turn_cancel("shutdown")
        self.invalidate_current_request()
        self.stop()
        for worker in list(self._workers):
            if hasattr(worker, "cancel_response") and callable(worker.cancel_response):
                try: worker.cancel_response()
                except Exception: pass
            elif hasattr(worker, "cancel") and worker.cancel is not None:
                worker.cancel.set()
            if worker.isRunning():
                worker.wait(1500)
        # 返回 True 表示全部退出，False 表示仍有 worker 在运行（供调用方参考）
        return not any(worker.isRunning() for worker in self._workers)
    @property
    def busy(self): return self._worker is not None and self._worker.isRunning()

    def request_terminal_pending(self, request_id: str | None) -> bool:
        worker = self._worker
        return bool(request_id and request_id == self._request_id
                    and (worker is None or not worker.isRunning()))

    @property
    def broadcast_finished(self) -> bool:
        """本实例是否参与进程级「回复完成」广播（默认 True）。"""
        return self._broadcast_finished
    def set_memory_extract_hook(self, hook) -> None:
        self.memory_extract_hook = hook

    def invalidate_current_request(self) -> None:
        self._invalidated = True
        self._completion = None

    def _valid_terminal(self, rid: str) -> bool:
        if not self._current(rid):
            return False
        predicate = self._request_acceptance
        if predicate is None:
            return True
        try:
            return bool(predicate(rid)) and self._current(rid)
        except Exception:
            log.exception("对话回合有效性判定失败")
            return False

    def set_broadcast_finished(self, enabled: bool) -> None:
        """开关本实例的全局广播策略（幂等；不影响本实例自己的信号与落盘）。

        助手面板用它把自己的 service 摘出广播；AI 的三个前端从不调用它，
        默认值保持原行为。
        """
        self._broadcast_finished = bool(enabled)
    def has_running_workers(self) -> bool:
        """还有没有没退出的 worker（含已 stop、线程仍在校尾的）。

        关窗即销毁的路径靠它决定「现在删还是等 worker 退了再删」：QThread 运行中
        被销毁会直接崩进程。``busy`` 只看当前那一只，会被上一轮的收尾线程漏掉。
        """
        return any(worker.isRunning() for worker in list(self._workers))
    def detach(self) -> None:
        """销毁前摘线：worker 已发出但尚未投递的排队信号不许再进本对象。

        关窗即销毁（``pet/chat/lifecycle.py``）之后，worker 的排队回调可能落在
        本对象已删之后——那时 ``self.stopped.emit`` 会抛
        "Signal source has been deleted"。置位后 ``_current`` 恒 False，全部
        排队回调第一行就返回（含 ``_cleanup``，不碰任何 Qt 对象）。
        """
        self._detached = True
        self.invalidate_current_request()
        self._note_turn_cancel("close")
        self.stop()
    def send(self,messages:list[dict[str,Any]],config:ProviderConfig,request_id=None,*,
             request_acceptance=None,memory_extract_hook=None):
        # 9A5a：**先**把上一轮停掉（它自己的流水才收得到 cancel 事实），再接管新回合的。
        self._note_turn_cancel("superseded"); self.stop(); rid=request_id or uuid.uuid4().hex; cancel=threading.Event(); worker=_Worker(self.provider,messages,config,cancel); self._request_id=rid; self._cancel=cancel; self._worker=worker
        # 本回合的事件流水（助手回合才有；普通 AI/角色是 None → 行为逐字节不变）。
        self._invalidated = False
        self._terminal_seen = False
        self._completion = None
        self._request_acceptance = request_acceptance
        self._request_memory_hook = memory_extract_hook
        self._turn_journal=getattr(config,'turn_journal',None)
        # 档 B 提炼上下文。**显式注入优先**（4.5.0 P0-1 记忆隐私）：装配侧知道"用户看得见
        # 的那一句话"是哪一句，就由它说（`ProviderConfig.memory_extract_text`，运行时字段）。
        # 助手面板喂给模型的 `request_text` 是"用户原话 + 附件正文"的拼接体，从它反推原话
        # 就会把附件里的文件内容当用户说过的话提炼进记忆。
        # `None`（旧调用方：普通 AI 对话 / 角色扮演 / 调度器）= 没有注入 → 下面这段扫描
        # 逐字节沿用旧逻辑，行为一个字都不变。
        self._extract_user_text=None; self._extract_config=config
        injected = getattr(config,'memory_extract_text',None)
        if isinstance(injected,str):
            # 空串是**有意义的取值**：这一轮用户什么都没打（只有附件）→ 不提炼
            # （完成时跳过空原话，不白花一次模型调用）。
            self._extract_user_text=injected
        else:
            # 本轮最后一条纯文本用户消息（图片等多模态形态不提炼）
            for m in reversed(messages):
                if isinstance(m,dict) and m.get('role')=='user' and isinstance(m.get('content'),str):
                    self._extract_user_text=m['content']; break
        self._workers.add(worker)
        self._request_provider = self.provider
        # 全部显式 QueuedConnection：worker 线程 emit 的信号若直连 lambda
        # 会在 worker 线程执行 _delta/_cleanup 等，与 GUI 线程的 busy()/
        # _request_id 读写构成数据竞态。队列投递保证回调只在 GUI 线程跑。
        worker.delta_received.connect(lambda text,rid=rid:self._delta(rid,text), Qt.QueuedConnection)
        worker.activity_received.connect(lambda kind,text,rid=rid:self._activity(rid,kind,text), Qt.QueuedConnection)
        worker.completed.connect(lambda text,rid=rid:self._finished(rid,text), Qt.QueuedConnection)
        worker.failed.connect(lambda text,rid=rid:self._error(rid,text), Qt.QueuedConnection)
        worker.stopped_by_user.connect(lambda rid=rid:self._stopped(rid), Qt.QueuedConnection)
        worker.finished.connect(lambda rid=rid:self._cleanup(rid), Qt.QueuedConnection)
        worker.finished.connect(lambda w=worker: self._workers.discard(w), Qt.QueuedConnection)
        self.started.emit(rid); worker.start(); return rid
    def stop(self):
        if self._worker is not None or self._cancel is not None:
            self._note_turn_cancel("user")
            self._announce_stopping()
        if self._worker is not None:
            if hasattr(self._worker, "cancel_response") and callable(self._worker.cancel_response):
                try: self._worker.cancel_response()
                except Exception: pass
            elif hasattr(self._worker, "cancel") and self._worker.cancel is not None:
                self._worker.cancel.set()
        elif self._cancel is not None:
            self._cancel.set()

    def _note_turn_cancel(self, source: str) -> None:
        """把"这一轮被停下来"落进回合流水（9A5a）。

        四个入口各记一次：`stop()`（停止按钮/其它前端的停止）、`shutdown()`（应用退出）、
        `detach()`（关窗收口）、`send()`（上一轮被新提交顶掉）。核心 chat 不 import
        助手层——流水对象是 `ProviderConfig` 上的运行期钩子，没有它（普通 AI/角色对话）
        时一个字节都不写；写失败只记日志，绝不拦住停止。

        `source` 只进事实口径（谁按下的停止），**不改变**任何中断行为；`stop()` 的签名
        故意不加参数，那会改掉所有调用方的契约，而停止本身一个字节都不该变。
        没有在飞回合时不记：关窗/退出在回合终态之后也会走到这里，那时记一条取消就是
        把"已经跑完"说成"被停下"。
        """
        if self._worker is None and self._cancel is None:
            return
        note = getattr(self._turn_journal, "note_cancel", None)
        if not callable(note):
            return
        try:
            note(source=source)
        except Exception:  # noqa: BLE001 - 流水是旁路，绝不许拦住停止
            log.warning('回合流水的取消事实写入失败（已跳过）', exc_info=True)

    def _announce_stopping(self):
        """按下停止的**当下**如实说一句（K5）。

        同步工具不会被杀线程打断：不解释清楚，用户点完"停止"会看到界面一动不动十几秒，
        然后突然冒出一条"已停下"。这里只说**接下来会发生什么**（下一步检查点停下 /
        做完就停），真正的终态仍由 worker 的 `_emit_stopped` 与工具结果落定。

        只认**属于本回合那个取消事件**的活动工具（`tool_execution.active_tools_for`）：
        进程里同时有别的窗口/调度器的工具在跑时，各自只看自己那条；没有归属就不说话
        ——"说错"比"少说一句"糟得多。

        每次新建一个旁白器（不复用 worker 线程那个，避免跨线程改它的合并计数）；
        任何异常都只丢这一行。
        """
        try:
            if self._detached:
                return  # 已摘线：排队回调一律不进本对象（同 `_current` 的约定）
            from . import tool_execution as _tx
            mine = _tx.active_tools_for(self._cancel)
            if not mine:
                return  # 没有归属信息：保持静默（不播报别人的工具）
            record = mine[0]
            lines = agent_progress.ProgressNarrator().stopping(
                tool=record.tool, cancel_mode=record.cancel_mode)
            rid = self._request_id
            if not rid:
                return
            for line in lines:
                self.activity.emit(rid, 'status', line)
        except Exception:  # noqa: BLE001 - 播报是旁路：坏了不许影响停止本身
            log.warning('停止提示渲染失败（已跳过）', exc_info=True)
    def _delta(self,rid,text):
        if self._current(rid): self.delta.emit(rid,text)
    def _activity(self,rid,kind,text):
        if self._current(rid): self.activity.emit(rid,kind,text)
    def _current(self, rid):
        return rid == self._request_id and not self._invalidated and not self._detached and isValid(self)

    def _begin_terminal(self, rid: str) -> bool:
        if rid != self._request_id or self._detached or self._terminal_seen or not isValid(self):
            return False
        self._terminal_seen = True
        if self._invalidated and self._cancel is not None and self._cancel.is_set():
            # A switch revoked delivery, not the cancellation receipt. A worker
            # terminal already queued before stop must also settle as stopped.
            self.stopped.emit(rid)
            return False
        if not self._valid_terminal(rid):
            self.discarded.emit(rid)
            return False
        return True

    def _finished(self, rid, text):
        if not self._begin_terminal(rid):
            return
        hook = self._request_memory_hook or self.memory_extract_hook
        self._completion = (text, self._extract_user_text, self._request_provider, self._extract_config,
                            hook, self._broadcast_finished)
        self.finished.emit(rid, text)

    def claim_finished(self, rid: str):
        """Claim an accepted completion once; the returned callback is independent of the next request."""
        if not self._current(rid) or self._completion is None:
            return None
        text, user_text, provider, config, hook, broadcast = self._completion
        self._completion = None

        def publish():
            nonlocal hook, broadcast
            memory_hook, hook = hook, None
            notify, broadcast = broadcast, False
            if memory_hook is not None and user_text and config is not None:
                try:
                    memory_hook(user_text, text, provider, config)
                except Exception:
                    log.exception("记忆提炼 hook 异常（已静默）")
            if notify:
                for callback in tuple(type(self)._global_finished_listeners):
                    try:
                        callback(text)
                    except Exception:
                        log.exception("对话完成广播回调失败")

        return publish

    def accept_finished(self, rid: str) -> bool:
        publish = self.claim_finished(rid)
        if publish is None:
            return False
        publish()
        return True

    def _error(self, rid, text):
        if self._begin_terminal(rid):
            self.error.emit(rid, text)

    def _stopped(self, rid):
        if self._begin_terminal(rid):
            self.stopped.emit(rid)
    def _cleanup(self,rid):
        if rid == self._request_id:
            self._worker=None; self._cancel=None; self._turn_journal=None
