"""聊天窗口的 Core 实现：ChatPort 的唯一实现者。

每个 ``(owner, pet_slot)`` 一个窗口；会话按 slot + 角色落盘，互不串流。
mod 通过端口注册「用户发送 / 停止」回调，窗口关闭只隐藏、不销毁历史。

``record()`` 允许在**没有窗口**的情况下把消息写进会话（「看看屏幕」这类静默同步），
所以每个方法的 ``state.window`` 都可能是 ``None``。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QThread, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

from ...chat.session_store import ChatSession, SessionStore
from ...contracts.speech import SpeechError, SpeechRequest
from . import model_switch
from .dsh_controller import DshHub
from .speech_text import clean_for_speech
from .styles import safe_accent
from .window import ChatWindow

logger = logging.getLogger("petcore.ui.chat")

#: 记忆只存文字：表情包/图片的 Markdown 语法不进检索与提示词。
_IMAGE_MARKUP = re.compile(r"!\[[^\]]*\]\([^)]*\)")

#: ASR 失败原因 → 用户能读的一行（不显示异常文本）。
_ASR_REASON_TEXT = {
    "disabled": "语音输入已在设置里关闭",
    "unsupported": "这台机器没有可用的系统语音识别",
    "no_device": "没有检测到麦克风",
    "busy": "上一段语音还在录制",
    "open": "麦克风被其它程序占用",
    "record": "录音失败",
    "unconfigured": "还没有填写本地识别服务地址",
    "insecure": "本地识别服务只允许 127.0.0.1 或 https",
    "network": "识别服务连不上",
    "timeout": "识别超时",
    "auth": "识别服务需要鉴权",
    "rate_limit": "识别请求过于频繁",
    "protocol": "识别服务返回了无法识别的响应",
    "empty": "没有识别出内容",
    "unavailable": "系统识别不可用",
    "too_large": "录音太长，无法识别",
    "not_recording": "没有在录音",
    "cancelled": "已取消录音",
}


def asr_reason_text(reason: object) -> str:
    return _ASR_REASON_TEXT.get(str(reason or ""), "语音输入失败")


#: DSH 实时帧的落盘合并窗口：逐帧 `store.save + _refresh_history` 会把 GUI 线程
#: 拖住（一次工具密集的回合几十帧、每帧重写整份会话并重建侧栏），400ms 合并一次
#: 既保证重开会话前数据已落盘（切换/关闭时会强制 flush），又不卡界面。
DSH_FLUSH_MS = 400


@dataclass
class _ChatState:
    owner: str
    slot: int
    store: SessionStore
    session: ChatSession
    window: ChatWindow | None = None
    submit_callback: Callable[[str, int], None] | None = None
    stop_callback: Callable[[int], None] | None = None
    active: bool = False
    #: 当前流式回答所属会话 id；切会话后迟到的 token/done 不许写进新会话。
    stream_session_id: str = ""
    #: 最近一次被用户看到/写入的时间戳：`show_view` 用它挑「用户正在用的那扇窗」。
    last_used: float = 0.0
    extras: dict = field(default_factory=dict)


class ChatController(QObject):
    """窗口 + 会话 + 流式合帧；对外只暴露 ChatPort 的语义。

    ``token/done/error`` 可能由 mod 的后台线程调用：这里用信号跨线程排队，
    GUI 线程只做合并刷新，绝不在 worker 线程碰控件。
    """

    token_received = Signal(str, str, int)
    reasoning_received = Signal(str, str, int)
    status_received = Signal(str, str, int)
    done_received = Signal(str, str, int)
    error_received = Signal(str, str, str, int)
    record_received = Signal(str, str, str, int)
    #: 外部 mod（含第三方）可能从自己的 SSE/worker 线程调 ChatPort。``append``
    #: 首次调用会创建整个 ChatWindow，``open`` 会显示/抬起窗口——都必须在 GUI
    #: 线程做；这里用信号排队，绝不让后台线程碰控件。
    append_received = Signal(str, str, str, int)
    open_received = Signal(str, int, str)
    #: `ChatPort.show_view` 也可能由 mod 的非 GUI 线程调用。
    show_view_received = Signal(str, str, int)

    def __init__(self, host, root: Path) -> None:
        super().__init__(host if isinstance(host, QObject) else None)
        self.host = host
        self.root = Path(root)
        self._states: dict[tuple[str, int], _ChatState] = {}
        self._submit_registry: dict[str, Callable[[str, int], None]] = {}
        self._stop_registry: dict[str, Callable[[int], None]] = {}
        self._channel_submit: dict[str, Callable[[str, int, str], None]] = {}
        self._channel_stop: dict[str, Callable[[int, str], None]] = {}
        self._recording_key: tuple[str, int] | None = None
        #: 逐条朗读的代数（按窗口）：新请求/停止只作废本窗口的旧回调。
        self._speech_seq: dict[tuple[str, int], int] = {}
        self._dsh_hub: DshHub | None = None
        self._model_lists: dict[tuple[str, str, str], tuple[str, ...]] = {}
        self._model_errors: dict[tuple[str, str, str], str] = {}
        self._model_loading: set[tuple[str, str, str]] = set()
        self._model_signals: dict[tuple[str, str, str], object] = {}
        self._asr = getattr(host, "asr", None)
        if self._asr is not None:
            self._asr.recording_changed.connect(self._on_asr_recording)
            self._asr.finished.connect(self._on_asr_finished)
            self._asr.failed.connect(self._on_asr_failed)
            partial = getattr(self._asr, "partial", None)
            if partial is not None:
                partial.connect(self._on_asr_partial)
        self.token_received.connect(self._apply_token)
        self.reasoning_received.connect(self._apply_reasoning)
        self.status_received.connect(self._apply_status)
        self.done_received.connect(self._apply_done)
        self.error_received.connect(self._apply_error)
        self.record_received.connect(self._apply_record)
        self.append_received.connect(self._apply_append)
        self.open_received.connect(self._apply_open)
        self.show_view_received.connect(self._apply_show_view)
        self.register_channel("dsh", self._submit_dsh, self._stop_dsh)

    # ---------------------------------------------------------------- 公共状态
    def states(self) -> dict[tuple[str, int], _ChatState]:
        return dict(self._states)

    def window_for(self, owner: str, slot: int | None = None) -> ChatWindow | None:
        key = (str(owner), self._slot(slot))
        state = self._states.get(key)
        return state.window if state is not None else None

    # ---------------------------------------------------------------- ChatPort
    def _on_gui_thread(self) -> bool:
        return QThread.currentThread() == self.thread()

    def open(self, owner: str, *, pet_slot: int | None = None, title: str = "") -> bool:
        slot = self._slot(pet_slot)
        if not self._on_gui_thread():
            self.open_received.emit(str(owner), int(slot), str(title or ""))
            return True
        return self._apply_open(str(owner), int(slot), str(title or ""))

    def _apply_open(self, owner: str, slot: int, title: str) -> bool:
        state = self._ensure(owner, slot)
        window = state.window
        if window is None:
            return False
        if title:
            window.setWindowTitle(str(title))
        window.show()
        if window.current_view() == "dsh":
            window.dsh_view.activate()
        window.raise_()
        window.activateWindow()
        state.last_used = time.monotonic()
        return True

    def show_view(
        self, owner: str, view_id: str, *, pet_slot: int | None = None
    ) -> bool:
        """打开/复用窗口并切到该扩展的对话窗视图（`chat_view`）。"""
        slot = self._slot(pet_slot)
        if not self._on_gui_thread():
            self.show_view_received.emit(str(owner), str(view_id), int(slot))
            return True
        return self._apply_show_view(str(owner), str(view_id), int(slot))

    def _apply_show_view(self, owner: str, view_id: str, slot: int) -> bool:
        target = f"{owner}:{view_id}"
        # 先确认这个视图真的存在，否则别把窗口拉起来又停在 AI 页（用户会以为坏了）。
        known = {spec.id for spec in self._chat_views()}
        if target not in known:
            return False
        # 视图是「对话窗的一页」，不是这个扩展的私有窗口：优先复用同一只桌宠
        # 已经在用的对话窗，没有才按扩展自己的 owner 建一个。
        state = self._recent_state(slot) or self._ensure(owner, slot)
        window = state.window
        if window is None:
            return False
        if not window.show_view(target):
            return False
        state.last_used = time.monotonic()
        window.show()
        window.raise_()
        window.activateWindow()
        return True

    def _recent_state(self, slot: int):
        slot = int(slot)
        found = None
        for (_owner, state_slot), state in self._states.items():
            if state_slot != slot or state.window is None:
                continue
            if found is None or state.last_used >= found.last_used:
                found = state
        return found

    def append(
        self, owner: str, role: str, text: str, *, pet_slot: int | None = None
    ) -> None:
        text = str(text or "").strip()
        if not text:
            return
        slot = self._slot(pet_slot)
        if not self._on_gui_thread():
            self.append_received.emit(
                str(owner), str(role or "user"), text, int(slot)
            )
            return
        self._apply_append(str(owner), str(role or "user"), text, int(slot))

    def _apply_append(self, owner: str, role: str, text: str, slot: int) -> None:
        state = self._ensure(owner, slot)
        state.last_used = time.monotonic()
        if state.window is not None:
            state.window.append_message(role, text)
        state.session.append(role, text)
        self._save(state)
        self._memory_note(state, role, text)

    def record(
        self, owner: str, role: str, text: str, *, pet_slot: int | None = None
    ) -> None:
        """静默写入历史：不创建、不显示窗口；窗口已存在时顺带补上气泡。

        ``record`` 可能由后台线程调用（「看看屏幕」的收尾），因此和
        ``token/done/error`` 一样走信号：GUI 线程才碰控件。
        """
        text = str(text or "").strip()
        if not text:
            return
        self.record_received.emit(str(owner), str(role or "user"), text, self._slot(pet_slot))

    def token(self, owner: str, delta: str, *, pet_slot: int | None = None) -> None:
        self.token_received.emit(str(owner), str(delta or ""), self._slot(pet_slot))

    def reasoning(self, owner: str, delta: str, *, pet_slot: int | None = None) -> None:
        """深度思考增量：只进已存在的窗口，不主动唤出对话窗。"""
        self.reasoning_received.emit(str(owner), str(delta or ""), self._slot(pet_slot))

    def status(self, owner: str, text: str, *, pet_slot: int | None = None) -> None:
        """联网检索进度行：只进已存在的窗口。"""
        self.status_received.emit(str(owner), str(text or ""), self._slot(pet_slot))

    def done(self, owner: str, text: str = "", *, pet_slot: int | None = None) -> None:
        self.done_received.emit(str(owner), str(text or ""), self._slot(pet_slot))

    def error(
        self,
        owner: str,
        reason: str,
        message: str = "",
        *,
        pet_slot: int | None = None,
    ) -> None:
        self.error_received.emit(
            str(owner), str(reason), str(message or ""), self._slot(pet_slot)
        )

    def history(self, owner: str, *, pet_slot: int | None = None) -> list[dict[str, str]]:
        state = self._ensure(owner, pet_slot, with_window=False)
        return [dict(item) for item in state.session.messages]

    def register_channel(
        self,
        channel: str,
        on_submit: Callable[[str, int, str], None],
        on_stop: Callable[[int, str], None] | None = None,
    ) -> Callable[[], None]:
        """注册某个通道的提交/停止处理；``ai`` 仍走兼容的 ``on_submit``。

        ``on_submit(text, slot, conversation_id)``；返回反注册函数。
        """
        name = str(channel or "").strip().lower()
        if not name:
            raise ValueError("channel is empty")
        self._channel_submit[name] = on_submit
        if on_stop is not None:
            self._channel_stop[name] = on_stop

        def unregister() -> None:
            if self._channel_submit.get(name) is on_submit:
                self._channel_submit.pop(name, None)
            if on_stop is not None and self._channel_stop.get(name) is on_stop:
                self._channel_stop.pop(name, None)

        return unregister

    def _memory_note(
        self, state: _ChatState, role: str, text: str, *, external_id: str = ""
    ) -> None:
        memory = getattr(self.host, "memory", None)
        if memory is None:
            return
        text = _IMAGE_MARKUP.sub("", str(text or "")).strip()
        if not text:
            return
        try:
            memory.append_message(
                text,
                role=str(role or "user"),
                channel=str(state.session.channel or "ai"),
                conversation_id=str(state.session.conversation_id or ""),
                is_owner=str(role or "") == "user",
                external_id=external_id,
                pet_slot=state.slot,
            )
        except Exception:
            logger.debug("memory note failed", exc_info=True)

    def open_channel(
        self,
        channel: str,
        conversation_id: str,
        title: str = "",
        *,
        owner: str,
        pet_slot: int | None = None,
    ) -> str:
        """打开/新建一个外部通道会话（DSH / QQ），并切到对应视图。"""
        state = self._ensure(owner, pet_slot)
        session = state.store.ensure_conversation(
            channel, conversation_id, title=title or "新会话"
        )
        self._cancel_stream_for_switch(state)
        state.session = session
        if state.window is not None:
            if session.channel == "dsh":
                state.window.dsh_view.load_local(session.messages)
                state.window.set_view("dsh")
                state.window.dsh_view.activate()
            else:
                state.window.load_messages(session.messages)
                state.window.set_view("ai")
        self._refresh_history(state)
        return session.session_id

    def ingest(
        self,
        record: dict,
        *,
        owner: str,
        pet_slot: int | None = None,
    ) -> str:
        """幂等写入一条外部消息（QQ/DSH），按 external_id 去重。

        不创建窗口；窗口已存在且当前正看这个会话时才补气泡。
        """
        item = dict(record or {})
        text = str(item.get("text") or item.get("content") or "").strip()
        if not text:
            return ""
        channel = str(item.get("channel") or "ai")
        conversation = str(item.get("conversation_id") or "")
        state = self._ensure(owner, pet_slot, with_window=False)
        session = state.store.ensure_conversation(
            channel, conversation, title=text.replace("\n", " ")[:40]
        )
        added = session.append(
            str(item.get("role") or "user"),
            text,
            message_id=str(item.get("id") or ""),
            ts=item.get("ts"),
            channel=channel,
            sender=str(item.get("sender") or ""),
            external_id=str(item.get("external_id") or ""),
            meta=item.get("meta") if isinstance(item.get("meta"), dict) else None,
        )
        if added:
            state.store.save(session)
            memory = getattr(self.host, "memory", None)
            if memory is not None:
                try:
                    memory.append_message(
                        text,
                        role=str(item.get("role") or "user"),
                        channel=channel,
                        conversation_id=conversation,
                        sender=str(item.get("sender") or ""),
                        sender_id=str(item.get("sender_id") or ""),
                        is_owner=str(item.get("role") or "user") == "user",
                        external_id=str(item.get("external_id") or ""),
                        ts=item.get("ts"),
                        pet_slot=state.slot,
                    )
                except Exception:
                    logger.debug("memory ingest note failed", exc_info=True)
            if state.window is not None:
                if state.session.session_id == session.session_id:
                    state.session = session
                    state.window.append_message(str(item.get("role") or "user"), text)
                self._refresh_history(state)
        return session.session_id

    def messages(
        self, session_id: str, *, owner: str, pet_slot: int | None = None
    ) -> list[dict]:
        state = self._ensure(owner, pet_slot, with_window=False)
        session = state.store.load(str(session_id or ""))
        return [] if session is None else [dict(item) for item in session.messages]

    def _dsh_conversation(self, state: _ChatState) -> str:
        sessions = state.store.list_sessions(include_archived=True, channel="dsh")
        if sessions:
            return str(sessions[0].conversation_id or "pet")
        return "pet"

    def _dsh_local(self, state: _ChatState) -> list[dict]:
        # 视口比 Hub 缓存更早激活时会走本地历史：先把内存里未落盘的帧写下去，
        # 否则刚到的 assistant 帧会在重开视图时“消失”。
        self._save_dsh_now(state)
        sessions = state.store.list_sessions(include_archived=True, channel="dsh")
        if not sessions:
            return []
        return [dict(item) for item in sessions[0].messages]

    def _dsh_context(self, state: _ChatState, text: str) -> dict:
        if not bool(self._config_get("dsh_memory_inject", True)):
            return {}
        memory = getattr(self.host, "memory", None)
        render = getattr(memory, "render_prompt", None)
        if not callable(render):
            return {}
        try:
            block = str(render("dsh", text, pet_slot=state.slot) or "").strip()
        except Exception:
            block = ""
        return {"memory": block, "source": "petcore"} if block else {}

    def _state_for_slot(self, slot: int) -> _ChatState | None:
        for state in self._states.values():
            if state.slot == int(slot):
                return state
        return None

    def _submit_dsh(self, text: str, slot: int, conversation: str) -> None:
        hub = self._dsh_hub
        if hub is None:
            return
        state = self._state_for_slot(slot)
        context = self._dsh_context(state, text) if state is not None else {}
        hub.send(text, context=context)

    def _stop_dsh(self, slot: int, conversation: str) -> None:
        hub = self._dsh_hub
        if hub is not None:
            hub.cancel()

    def _on_dsh_new(self, key: tuple[str, int], session_id: str) -> None:
        state = self._states.get(key)
        if state is None or not session_id:
            return
        self._flush_dsh(state)
        self.open_channel(
            "dsh",
            str(session_id),
            "DSH 会话",
            owner=state.owner,
            pet_slot=state.slot,
        )
        hub = self._dsh_hub
        if hub is not None:
            clear = getattr(hub, "clear_history", None)
            if callable(clear):
                clear()

    def _on_dsh_submit(self, key: tuple[str, int], text: str) -> None:
        state = self._states.get(key)
        hub = self._dsh_hub
        if state is None or hub is None:
            return
        value = str(text or "").strip()
        if not value:
            return
        self._flush_dsh(state)
        if state.session.channel != "dsh":
            conversation = self._dsh_conversation(state)
            state.session = self._dsh_session(state, conversation)
        state.session.append("user", value, channel="dsh")
        self._save(state)
        self._memory_note(state, "user", value)
        context = self._dsh_context(state, value)
        hub.send(value, context=context)

    def _persist_dsh_frame(self, state: _ChatState, frame) -> None:
        if not isinstance(frame, dict):
            return
        kind = str(frame.get("kind") or "")
        if kind not in {"user", "assistant", "tool-call", "tool-result"}:
            return
        conversation = str(frame.get("sessionId") or "pet")
        session = self._dsh_session(state, conversation)
        boot = ""
        hub = self._dsh_hub
        if hub is not None:
            getter = getattr(hub, "boot_id", None)
            if callable(getter):
                boot = str(getter() or "")
        external = f"dsh:{boot or 'boot'}:{conversation}:{frame.get('seq')}:{kind}"
        if kind == "user":
            text = str(frame.get("text") or "")
            last = session.messages[-1] if session.messages else None
            if (
                isinstance(last, dict)
                and last.get("role") == "user"
                and str(last.get("content") or "") == text
            ):
                return
            added = session.append(
                "user",
                text,
                channel="dsh",
                external_id=external,
            )
        elif kind == "assistant":
            added = session.append(
                "assistant",
                str(frame.get("text") or ""),
                channel="dsh",
                external_id=external,
                meta={"reasoning": str(frame.get("reasoning") or "")},
            )
        elif kind == "tool-call":
            added = session.append(
                "tool",
                f"{frame.get('tool') or ''} {frame.get('args') or ''}".strip(),
                channel="dsh",
                external_id=external,
                meta={"kind": "call", "callId": frame.get("callId") or ""},
            )
        else:
            added = session.append(
                "tool",
                str(frame.get("text") or ""),
                channel="dsh",
                external_id=external,
                meta={
                    "kind": "result",
                    "callId": frame.get("callId") or "",
                    "ok": bool(frame.get("ok", True)),
                },
            )
        if added:
            if state.session.session_id == session.session_id:
                # 同一会话的新对象才是磁盘真相；否则关闭窗口时 _save(state) 会用
                # 打开时的旧快照把刚写入的 assistant/tool 消息覆盖掉。
                state.session = session
            self._mark_dsh_dirty(state, session)

    def _dsh_session(self, state: _ChatState, conversation: str) -> ChatSession:
        """按会话 id 缓存 DSH 会话对象：逐帧 `ensure_conversation` 会读整目录。"""
        cache = state.extras.setdefault("dsh_sessions", {})
        session = cache.get(conversation)
        if session is None:
            session = state.store.ensure_conversation(
                "dsh", conversation, title="DSH 会话"
            )
            cache[conversation] = session
        return session

    def _mark_dsh_dirty(self, state: _ChatState, session: ChatSession) -> None:
        """标记会话有未落盘帧；400ms 合并写一次，不再每帧写盘 + 重建侧栏。"""
        state.extras.setdefault("dsh_dirty", set()).add(session.session_id)
        timer = state.extras.get("dsh_flush_timer")
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(DSH_FLUSH_MS)
            timer.timeout.connect(lambda s=state: self._flush_dsh(s))
            state.extras["dsh_flush_timer"] = timer
        if not timer.isActive():
            timer.start()

    def _save_dsh_now(self, state: _ChatState) -> bool:
        dirty = state.extras.pop("dsh_dirty", set())
        if not dirty:
            return False
        sessions = state.extras.get("dsh_sessions") or {}
        for session in list(sessions.values()):
            if session.session_id not in dirty:
                continue
            try:
                state.store.save(session)
            except OSError:
                logger.warning("dsh session save failed", exc_info=True)
        return True

    def _flush_dsh(self, state: _ChatState) -> None:
        timer = state.extras.get("dsh_flush_timer")
        if timer is not None and timer.isActive():
            timer.stop()
        if self._save_dsh_now(state) and state.window is not None:
            self._refresh_history(state)

    def append_to_session(
        self, owner: str, role: str, text: str, *, pet_slot: int | None = None
    ) -> None:
        """同步写入会话（快速对话用）：有完整窗口时顺带补气泡。"""
        state = self._ensure(owner, pet_slot, with_window=False)
        if not str(text or "").strip():
            return
        state.session.append(role, text)
        self._save(state)
        self._memory_note(state, role, text)
        if state.window is not None:
            state.window.append_message(role, text)
            self._refresh_history(state)

    def take_attachments(
        self, owner: str, *, pet_slot: int | None = None
    ) -> list[dict]:
        """取走该 ``(owner, slot)`` 上一次提交的附件（取一次即清空）。"""
        state = self._states.get((str(owner), self._slot(pet_slot)))
        if state is None:
            return []
        items = state.extras.pop("attachments", None) or []
        return [dict(item) for item in items if isinstance(item, dict)]

    def close_windows(self) -> None:
        """Run normal chat cleanup before Qt asks visible windows to veto quit."""
        for state in tuple(self._states.values()):
            if state.window is not None and state.window.isVisible():
                state.window.close()

    def close(self, owner: str, *, pet_slot: int | None = None) -> None:
        state = self._states.get((str(owner), self._slot(pet_slot)))
        if state is not None and state.window is not None:
            state.window.dsh_view.deactivate()
            state.window.hide()

    def cancel(self, owner: str, *, pet_slot: int | None = None) -> None:
        state = self._states.get((str(owner), self._slot(pet_slot)))
        if state is None:
            return
        if state.stop_callback is not None:
            try:
                state.stop_callback(state.slot)
            except Exception:
                logger.exception("chat stop callback failed")
        channel = str(state.session.channel or "ai")
        channel_stop = self._channel_stop.get(channel)
        if channel != "ai" and channel_stop is not None:
            try:
                channel_stop(state.slot, str(state.session.conversation_id or ""))
            except Exception:
                logger.exception("chat channel stop callback failed")
        if state.window is not None:
            state.window.finish_stream(state.window.stream_text())
        state.active = False

    def is_open(self, owner: str, *, pet_slot: int | None = None) -> bool:
        state = self._states.get((str(owner), self._slot(pet_slot)))
        return bool(state is not None and state.window is not None and state.window.isVisible())

    def apply_appearance(
        self,
        *,
        background=None,
        accent=None,
        always_on_top=None,
        follow=None,
        dark=None,
        owner=None,
    ) -> None:
        """把外观实时推到已存在的聊天窗；``None`` 表示读当前配置。

        只改窗口外观，不创建窗口、不唤起窗口（``record`` 的静默语义不变）。
        值没变的窗口不动，避免每次保存设置都重建 QSS / 重放置顶。
        """
        target_background = (
            str(self._config_get("chat_background", "") or "")
            if background is None
            else str(background or "").strip()
        )
        target_accent = safe_accent(
            self._config_get("chat_accent", "") if accent is None else accent
        )
        target_on_top = (
            bool(self._config_get("chat_always_on_top", False))
            if always_on_top is None
            else bool(always_on_top)
        )
        target_follow = (
            bool(self._config_get("chat_follow_pet", False))
            if follow is None
            else bool(follow)
        )
        target_font_size = self._font_size()
        target_font_family = self._font_family()
        target_dark = (
            bool(self._config_get("chat_dark_mode", False))
            if dark is None
            else bool(dark)
        )
        wanted_owner = None if owner is None else str(owner)
        for (key_owner, _slot), state in self._states.items():
            if wanted_owner is not None and key_owner != wanted_owner:
                continue
            window = state.window
            if window is None:
                continue
            try:
                # 桌宠窗口可能被收回后重建：跟随前先换绑到当前那只。
                pet_window = self._pet_window(state.slot)
                if pet_window is not None:
                    window.set_pet_window(pet_window)
                if window.background_value() != target_background:
                    window.set_background(target_background)
                if str(window.accent_color).lower() != target_accent.lower():
                    window.set_accent(target_accent)
                if window.is_always_on_top() != target_on_top:
                    window.set_always_on_top(target_on_top)
                if window.follows_pet() != target_follow:
                    window.set_follow_pet(target_follow)
                if window.font_size() != target_font_size:
                    window.set_font_size(target_font_size)
                if window.font_family() != target_font_family:
                    window.set_font_family(target_font_family)
                if window.is_dark() != target_dark:
                    window.set_dark(target_dark)
            except RuntimeError:
                logger.debug("chat window is already gone", exc_info=True)

    def on_submit(
        self, owner: str, callback: Callable[[str, int], None]
    ) -> Callable[[], None]:
        owner = str(owner)
        self._submit_registry[owner] = callback
        return lambda: self._submit_registry.pop(owner, None)

    def on_stop(self, owner: str, callback: Callable[[int], None]) -> Callable[[], None]:
        owner = str(owner)
        self._stop_registry[owner] = callback
        return lambda: self._stop_registry.pop(owner, None)

    # ---------------------------------------------------------------- 内部
    def _slot(self, slot: int | None) -> int:
        if slot is not None:
            try:
                return max(0, int(slot))
            except (TypeError, ValueError):
                return 0
        return 0

    def _config(self):
        return getattr(self.host, "config", None)

    def _config_get(self, key: str, default=None):
        config = self._config()
        if config is None:
            return default
        try:
            value = config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _pet_window(self, slot: int):
        """该 slot 的桌宠窗口；不可用/已销毁时返回 None。"""
        try:
            slot = int(slot)
        except (TypeError, ValueError):
            slot = 0
        pets = getattr(self.host, "pets", None)
        window = None
        if pets is not None:
            try:
                window = pets.window_for_slot(slot)
            except Exception:
                window = None
        if window is None and slot == 0:
            window = getattr(self.host, "window", None)
        if window is None:
            return None
        probe = getattr(window, "isVisible", None)
        if callable(probe):
            try:
                probe()
            except RuntimeError:
                return None
        return window

    def _on_layout_requested(self, state: _ChatState, layout: str) -> None:
        """切换桌面/手机版：落盘后重建同一 (owner, slot) 的窗口。"""
        if state.active:
            window = state.window
            shower = getattr(window, "show_error", None)
            if callable(shower):
                shower("busy", "回答中不能切换布局，等这次回答结束再试。")
            return
        target = "phone" if str(layout or "").strip().lower() == "phone" else "desktop"
        config = self._config()
        if config is not None:
            try:
                config.set("chat_layout", target)
                config.save()
            except OSError:
                logger.warning("chat layout save failed", exc_info=True)
        window = state.window
        state.window = None
        if window is not None:
            window.close()
            window.deleteLater()
        self._create_window(state)
        if state.window is not None:
            state.window.show()

    def _open_chat_settings(self, state: _ChatState) -> None:
        """标题栏齿轮：打开设置窗并跳到 AI 对话的外观段。

        扩展没装时 ``extension:chat`` 选不中，退回「API 与账户」——那里是用户
        最常需要先配的服务/Key，比停在第一页有用。
        """
        opener = getattr(self.host, "open_settings", None)
        if not callable(opener):
            return
        page = "extension:chat#对话窗外观"
        window = self._pet_window(state.slot)
        try:
            selected = opener(page, window=window)
        except TypeError:
            selected = opener(page)
        if selected is False:
            try:
                opener("api", window=window)
            except TypeError:
                opener("api")

    def _character_for(self, slot: int) -> str:
        pets = getattr(self.host, "pets", None)
        if pets is not None:
            window = pets.window_for_slot(slot)
            config = getattr(window, "config", None)
            if config is not None:
                return str(config.get("character") or "default")
        config = self._config()
        if config is not None:
            return str(config.get("character") or "default")
        return "default"

    def _trash_retention_days(self) -> int:
        """回收站保留天数；0 = 不自动清理。"""
        try:
            return max(0, int(self._config_get("chat_trash_retention_days", 30) or 0))
        except (TypeError, ValueError):
            return 30

    def _ensure(
        self, owner: str, pet_slot: int | None, *, with_window: bool = True
    ) -> _ChatState:
        owner = str(owner)
        slot = self._slot(pet_slot)
        key = (owner, slot)
        state = self._states.get(key)
        if state is None:
            store = SessionStore(self.root, slot=slot, character_id=self._character_for(slot))
            days = self._trash_retention_days()
            if days > 0:
                try:
                    store.purge(days)
                except OSError:
                    logger.warning("chat trash purge failed", exc_info=True)
            sessions = store.list_sessions(channel="ai")
            session = sessions[0] if sessions else store.new_session()
            state = _ChatState(
                owner=owner, slot=slot, store=store, session=session, window=None
            )
            self._states[key] = state
        if with_window and state.window is None:
            self._create_window(state)
        return state

    def _create_window(self, state: _ChatState) -> ChatWindow:
        key = (state.owner, state.slot)
        dsh = getattr(self.host, "dsh", None)
        if dsh is not None and self._dsh_hub is None:
            # 一个进程一条 SSE：多个聊天窗共享同一份 DSH 帧与审批状态。
            self._dsh_hub = DshHub(
                dsh,
                self,
                on_frame=lambda frame, state=state: self._persist_dsh_frame(state, frame),
                local_history=lambda state=state: self._dsh_local(state),
                history_limit=int(self._config_get("dsh_history_limit", 200) or 200),
            )
            # 审批是全局事件：只在创建 Hub 时接一次，别按窗口重复接（否则每开
            # 一个聊天窗就会把同一条审批通知多次）。
            self._dsh_hub.approval_pending.connect(self._on_dsh_approval)
        from .phone_window import PhoneChatWindow

        window_cls = (
            PhoneChatWindow
            if str(self._config_get("chat_layout", "desktop") or "desktop") == "phone"
            else ChatWindow
        )
        window = window_cls(
            title=self._title(state.owner, state.slot),
            font_size=self._font_size(),
            font_family=self._font_family(),
            dsh=dsh,
            dsh_hub=self._dsh_hub,
            dsh_enabled=bool(self._config_get("chat_dsh_mode", False)),
            character_id=self._character_for(state.slot),
            accent=str(self._config_get("chat_accent", "") or ""),
            background=str(self._config_get("chat_background", "") or ""),
            always_on_top=bool(self._config_get("chat_always_on_top", False)),
            provider=str(self._config_get("ai_model", "") or ""),
            pet_window=self._pet_window(state.slot),
            follow_pet=bool(self._config_get("chat_follow_pet", False)),
            views=self._chat_views(),
            dark=bool(self._config_get("chat_dark_mode", False)),
            pet_slot=state.slot,
        )
        window.submitted.connect(lambda text, s=key: self._on_submit(s, text))
        window.stop_requested.connect(lambda s=key: self._on_stop(s))
        window.cleared.connect(lambda s=key: self._on_clear(s))
        window.session_selected.connect(
            lambda session_id, s=key: self._on_session(s, session_id)
        )
        window.closed.connect(lambda s=key: self._on_closed(s))
        window.pin_toggled.connect(self._on_pin_toggled)
        window.dark_toggled.connect(self._on_dark_toggled)
        window.model_selected.connect(
            lambda model, s=state: self._on_model_selected(s, model)
        )
        window.service_selected.connect(
            lambda service_id, s=state: self._on_service_selected(s, service_id)
        )
        window.model_menu_opened.connect(
            lambda s=state: self._on_model_menu_opened(s)
        )
        window.model_refresh_requested.connect(
            lambda s=state: self._on_model_refresh_requested(s)
        )
        window.model_settings_requested.connect(
            lambda s=state: self._open_model_settings(s)
        )
        window.settings_requested.connect(
            lambda s=state: self._open_chat_settings(s)
        )
        window.layout_requested.connect(
            lambda layout, s=state: self._on_layout_requested(s, layout)
        )
        window.record_requested.connect(lambda key=key: self._start_recording(key))
        window.record_stopped.connect(lambda key=key: self._stop_recording(key))
        window.speech_requested.connect(
            lambda text, s=key: self._speak_reply(s, text)
        )
        window.speech_stop_requested.connect(
            lambda s=key: self._stop_speech(s)
        )
        window.session_archive_requested.connect(
            lambda session_id, archived, s=state: self._on_archive(
                s, session_id, archived
            )
        )
        window.session_delete_requested.connect(
            lambda session_id, s=state: self._on_delete(s, session_id)
        )
        window.trash_requested.connect(lambda s=state: self._open_trash(s))
        window.archived_toggled.connect(
            lambda _checked=False, s=state: self._refresh_history(s)
        )
        window.dsh_view.set_context_provider(
            lambda text, s=state: self._dsh_context(s, text)
        )
        window.dsh_session_started.connect(
            lambda session_id, s=key: self._on_dsh_new(s, session_id)
        )
        window.dsh_submitted.connect(
            lambda text, s=key: self._on_dsh_submit(s, text)
        )
        window.view_changed.connect(
            lambda view, s=key: self._on_view_changed(s, view)
        )
        if window.dsh_enabled() and self._dsh_hub is not None:
            # 窗口存在 + DSH 模式开着 → 常驻订阅，用户停在 AI 视图也收得到审批。
            self._dsh_hub.acquire_persistent()
        if self._asr is None:
            window.composer.record_button.hide()
        try:
            sessions = state.store.list_sessions()
        except OSError:
            sessions = []
        window.set_history(sessions, state.session.session_id)
        try:
            window.set_trash_count(len(state.store.list_trashed()))
        except OSError:
            pass
        window.load_messages(state.session.messages)
        window.set_model_state(self._model_menu_state())
        state.window = window
        return window

    def _chat_views(self) -> list:
        """本窗口可用的扩展视图（`chat_view` 贡献）；没有扩展时为空。"""
        features = getattr(self.host, "features", None)
        getter = getattr(features, "chat_views", None)
        if not callable(getter):
            return []
        try:
            return list(getter())
        except Exception:  # noqa: BLE001 - 扩展收集失败不许影响对话窗
            logger.warning("chat views collection failed", exc_info=True)
            return []

    def _title(self, owner: str, slot: int) -> str:
        suffix = "主桌宠" if slot == 0 else f"桌宠 {slot}"
        return f"AI 对话 · {suffix}"

    def _font_size(self) -> int:
        try:
            override = int(self._config_get("chat_font_size", 0) or 0)
        except (TypeError, ValueError):
            override = 0
        if override > 0:
            return override
        try:
            return int(self._config_get("ui_font_size", 13))
        except (TypeError, ValueError):
            return 13

    def _font_family(self) -> str:
        return str(self._config_get("chat_font_family", "") or "").strip()

    def _save(self, state: _ChatState) -> None:
        try:
            state.store.save(state.session)
        except OSError:
            logger.warning("chat session save failed", exc_info=True)

    def _apply_record(self, owner: str, role: str, text: str, slot: int) -> None:
        self.append_to_session(owner, role, text, pet_slot=slot)

    def _notify_island(self, state: str) -> None:
        """把「AI 工作中 / 完成 / 出错」推给灵动岛状态点（没有岛就静默）。"""
        notify = getattr(self.host, "notify_agent_state", None)
        if not callable(notify):
            return
        try:
            notify(state, source="chat")
        except TypeError:
            try:
                notify(state)
            except Exception:  # noqa: BLE001
                logger.debug("island state notify failed", exc_info=True)
        except Exception:  # noqa: BLE001 - 状态点坏了不许影响对话
            logger.debug("island state notify failed", exc_info=True)

    def _apply_token(self, owner: str, delta: str, slot: int) -> None:
        state = self._ensure(owner, slot)
        window = state.window
        if window is None:
            return
        if (
            state.stream_session_id
            and state.stream_session_id != state.session.session_id
        ):
            return
        if not state.active:
            window.begin_stream()
            state.session.append("assistant", "")
            state.active = True
            state.stream_session_id = state.session.session_id
            self._notify_island("working")
        window.append_token(delta)

    def _begin_stream_if_needed(self, state: _ChatState) -> None:
        if state.active or state.window is None:
            return
        if (
            state.stream_session_id
            and state.stream_session_id != state.session.session_id
        ):
            return
        state.window.begin_stream()
        state.session.append("assistant", "")
        state.active = True
        state.stream_session_id = state.session.session_id
        self._notify_island("working")

    def _apply_reasoning(self, owner: str, delta: str, slot: int) -> None:
        state = self._ensure(owner, slot, with_window=False)
        if state.window is None or not delta:
            return
        self._begin_stream_if_needed(state)
        state.window.append_reasoning(delta)

    def _apply_status(self, owner: str, text: str, slot: int) -> None:
        state = self._ensure(owner, slot, with_window=False)
        if state.window is None or not text:
            return
        self._begin_stream_if_needed(state)
        state.window.add_activity(text)

    def _apply_done(self, owner: str, text: str, slot: int) -> None:
        state = self._ensure(owner, slot)
        if (
            state.stream_session_id
            and state.stream_session_id != state.session.session_id
        ):
            # 用户在回答中途归档/删除/切换了会话：迟到的 done 属于旧会话，
            # 不许 append 到新会话头上。
            state.active = False
            state.stream_session_id = ""
            return
        window = state.window
        thinking = ("", [])
        if window is not None:
            window.finish_stream(text)
            thinking = window.last_thinking()
            self._notify_island("done")
        final = str(text or "")
        if not final:
            if window is not None:
                messages = window.messages()
                final = messages[-1]["content"] if messages else ""
            elif state.session.messages:
                final = str(state.session.messages[-1].get("content") or "")
        # 用窗口的最终内容覆盖会话里那条空的 assistant 记录。
        if state.session.messages and state.session.messages[-1].get("role") == "assistant":
            record = state.session.messages[-1]
            record["content"] = final[:24_000]
            self._remember_thinking(record, thinking)
        elif final:
            state.session.append("assistant", final)
            self._remember_thinking(state.session.messages[-1], thinking)
        state.active = False
        state.stream_session_id = ""
        self._save(state)
        self._memory_note(state, "assistant", final)
        self._refresh_history(state)

    @staticmethod
    def _remember_thinking(record: dict, thinking: tuple[str, list[str]]) -> None:
        """思维链/检索进度随 assistant 记录落盘；没有就保持旧会话格式。"""
        reasoning, activity = thinking
        if reasoning:
            record["reasoning"] = str(reasoning)[:24_000]
        if activity:
            record["activity"] = [str(line)[:500] for line in activity][-40:]

    def _apply_error(self, owner: str, reason: str, message: str, slot: int) -> None:
        state = self._ensure(owner, slot)
        if state.window is not None:
            state.window.show_error(reason, message)
        self._notify_island("error")
        if state.session.messages and state.session.messages[-1].get("content") == "":
            state.session.messages.pop()
        state.active = False
        self._save(state)

    def _on_submit(self, key: tuple[str, int], text: str) -> None:
        state = self._states.get(key)
        if state is None or state.window is None:
            return
        attachments = state.window.take_attachments()
        channel = str(state.session.channel or "ai")
        callback = self._submit_registry.get(state.owner)
        channel_callback = self._channel_submit.get(channel)
        if channel == "ai":
            handler = callback
        else:
            handler = channel_callback
        if handler is None:
            state.window.show_error("no_handler", "没有扩展接管这个对话窗口")
            return
        if attachments:
            state.extras["attachments"] = attachments
        # 新一轮用户消息：清掉上一轮流式守卫，允许本会话开始新回答。
        state.stream_session_id = ""
        state.window.append_message("user", text)
        state.session.append("user", text)
        self._save(state)
        self._memory_note(state, "user", text)
        self._refresh_history(state)
        try:
            if channel == "ai":
                handler(text, state.slot)
            else:
                handler(text, state.slot, str(state.session.conversation_id or ""))
        except Exception:
            logger.exception("chat submit callback failed")
            state.window.show_error("handler_failed", "扩展处理消息时出错")

    def _on_stop(self, key: tuple[str, int]) -> None:
        state = self._states.get(key)
        if state is None:
            return
        self.cancel(state.owner, pet_slot=state.slot)

    def _on_clear(self, key: tuple[str, int]) -> None:
        state = self._states.get(key)
        if state is None:
            return
        state.session = state.store.new_session()
        state.active = False
        state.stream_session_id = ""
        state.extras.pop("attachments", None)
        self._refresh_history(state)

    def _on_session(self, key: tuple[str, int], session_id: str) -> None:
        state = self._states.get(key)
        if state is None:
            return
        state.last_used = time.monotonic()
        self._flush_dsh(state)
        self._cancel_stream_for_switch(state)
        if not session_id:
            state.session = state.store.new_session()
            if state.window is not None:
                state.window.load_messages([])
                # 从扩展视图（如网页 AI）点「新对话」要回到 AI 页，否则看起来"没反应"。
                state.window.set_view("ai")
        else:
            loaded = state.store.load(session_id)
            if loaded is None:
                return
            state.session = loaded
            if state.window is not None:
                if loaded.channel == "dsh":
                    state.window.dsh_view.load_local(loaded.messages)
                    state.window.set_view("dsh")
                else:
                    state.window.load_messages(loaded.messages)
                    state.window.set_view("ai")
        state.active = False
        self._refresh_history(state)

    def _channel_session(self, state: _ChatState, channel: str) -> ChatSession:
        """取该通道最近更新的会话；没有就新建一条（DSH 用固定 conversation）。"""
        channel = str(channel or "ai")
        try:
            sessions = state.store.list_sessions(channel=channel)
        except OSError:
            sessions = []
        if sessions:
            return sessions[0]
        if channel == "dsh":
            return state.store.ensure_conversation("dsh", "pet", title="DSH 会话")
        return state.store.new_session()

    def _on_view_changed(self, key: tuple[str, int], view: str) -> None:
        """视图切换 = 会话通道切换：界面显示哪一路，输入就发到哪一路。

        以前只换 ``QStackedWidget`` 的页，``state.session`` 还是 DSH 会话，
        关掉 DSH 后在 AI 输入框里打字仍然发给 DSH（用户说的「还卡在 DSH 里」）。
        """
        state = self._states.get(key)
        if state is None:
            return
        # 切走之前先落盘：DSH 缓存对象里的最新帧还没写进文件，下面的
        # `_channel_session` 会从磁盘重新读一份，不 flush 就会丢最后几帧。
        self._flush_dsh(state)
        target = "dsh" if str(view or "").lower() == "dsh" else "ai"
        config = self._config()
        if config is not None:
            try:
                if bool(config.get("chat_dsh_mode")) != (target == "dsh"):
                    config.set("chat_dsh_mode", target == "dsh")
                    config.save()
            except OSError:
                logger.warning("chat dsh mode save failed", exc_info=True)
        if state.window is not None:
            state.window.set_dsh_enabled(target == "dsh")
        current = str(getattr(state.session, "channel", "ai") or "ai")
        if current == target:
            self._refresh_history(state)
            return
        if target == "dsh":
            session = self._dsh_session(state, self._dsh_conversation(state))
        else:
            session = self._channel_session(state, target)
        self._cancel_stream_for_switch(state)
        state.session = session
        state.active = False
        if state.window is not None:
            if target == "dsh":
                state.window.dsh_view.load_local(session.messages)
            else:
                state.window.load_messages(session.messages)
        self._refresh_history(state)

    def _on_dsh_approval(self, frame) -> None:
        """审批到达：气泡 + 把聊天窗切到 DSH（窗口关着也要让它可见）。

        真机事故：卡片在 00:34:43 挂起，用户停在 AI 视图看不到，10 分钟后
        自动作废，命令行什么也没执行。
        """
        if not self._states or not isinstance(frame, dict):
            return
        started = time.perf_counter()
        state = next(iter(self._states.values()), None)
        if state is None:
            return
        tool = str(frame.get("tool") or "工具")
        port = getattr(self.host, "presentation_port", None)
        if callable(port):
            try:
                port().for_slot(state.slot).say(
                    f"需要你确认：要跑一下 {tool}（AI 对话 → DSH）",
                    duration_ms=8000,
                    force=True,
                )
            except Exception:  # noqa: BLE001 - 冒泡失败不能挡审批
                logger.debug("dsh approval bubble failed", exc_info=True)
        if state.window is None:
            state = self._ensure(state.owner, state.slot)
        window = state.window
        if window is None:
            return
        if not window.dsh_enabled():
            window.set_dsh_enabled(True)
            config = self._config()
            if config is not None:
                try:
                    config.set("chat_dsh_mode", True)
                    config.save()
                except OSError:
                    logger.warning("chat dsh mode save failed", exc_info=True)
        window.set_view("dsh")
        window.show()
        window.raise_()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.debug("dsh approval UI prepared in %.0f ms", elapsed_ms)
        if elapsed_ms >= 1000.0:
            # 现场留痕：审批路径再出现秒级停顿，日志能直接指出是哪一段。
            logger.warning("dsh approval UI took %.0f ms", elapsed_ms)

    def _on_archive(
        self, state: _ChatState, session_id: str, archived: bool
    ) -> None:
        session_id = str(session_id or "")
        if not session_id:
            return
        try:
            state.store.archive(session_id, bool(archived))
        except OSError:
            logger.warning("chat session archive failed", exc_info=True)
            return
        showing = bool(state.window and state.window.is_showing_archived())
        if archived and not showing and state.session.session_id == session_id:
            self._load_fallback(state)
        self._refresh_history(state)

    def _open_trash(self, state: _ChatState) -> None:
        from .trash_dialog import TrashDialog

        dialog = TrashDialog(
            state.store,
            retention_days=self._trash_retention_days(),
            parent=state.window,
        )
        dialog.changed.connect(lambda s=state: self._refresh_history(s))
        dialog.exec()

    def _on_delete(self, state: _ChatState, session_id: str) -> None:
        session_id = str(session_id or "")
        if not session_id:
            return
        title = "这个会话"
        if state.window is not None:
            getter = getattr(state.window, "session_title", None)
            if callable(getter):
                title = str(getter(session_id) or title)
            else:
                title = state.window._session_titles.get(session_id, title)
        days = self._trash_retention_days()
        keep = f"保留 {days} 天，可在回收站恢复" if days else "可在回收站恢复"
        answer = QMessageBox.question(
            state.window,
            "删除会话",
            f"确定删除「{title}」？会话会移入回收站，{keep}。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            state.store.trash(session_id)
        except OSError:
            logger.warning("chat session trash failed", exc_info=True)
            return
        if state.session.session_id == session_id:
            self._load_fallback(state)
        self._refresh_history(state)

    def _cancel_stream_for_switch(self, state: _ChatState) -> None:
        if state.active:
            try:
                self.cancel(state.owner, pet_slot=state.slot)
            except Exception:
                logger.warning("cancel stream before switching failed", exc_info=True)
        state.active = False

    def _load_fallback(self, state: _ChatState) -> None:
        """当前会话被归档/删除/隐藏后，切到下一个可见会话或新建。"""
        self._flush_dsh(state)
        # 流式回答还在吐 token 时切会话：先取消，迟到的 done 由
        # stream_session_id 守卫丢弃，不会写进新会话。
        self._cancel_stream_for_switch(state)
        showing = bool(state.window and state.window.is_showing_archived())
        channel = str(state.session.channel or "ai")
        try:
            sessions = state.store.list_sessions(
                include_archived=showing, channel=channel
            )
            if not sessions and channel != "ai":
                sessions = state.store.list_sessions(
                    include_archived=showing, channel="ai"
                )
        except OSError:
            sessions = []
        if sessions:
            state.session = sessions[0]
        else:
            state.session = state.store.new_session()
        state.active = False
        if state.window is not None:
            if state.session.channel == "dsh":
                state.window.dsh_view.load_local(state.session.messages)
                state.window.set_view("dsh")
            else:
                state.window.load_messages(state.session.messages)
                state.window.set_view("ai")

    # ---------------------------------------------------------------- 语音输入
    def _window_for_key(self, key: tuple[str, int]) -> ChatWindow | None:
        state = self._states.get(key)
        return state.window if state is not None else None

    def _start_recording(self, key: tuple[str, int]) -> None:
        asr = self._asr
        window = self._window_for_key(key)
        if asr is None or window is None:
            return
        if self._recording_key is not None:
            window.set_recording(False, "上一段语音还没结束")
            return
        self._recording_key = key
        if not asr.start():
            self._recording_key = None
            window.set_recording(False, "麦克风不可用或正在识别")
            return
        window.set_recording(True, "正在录音…再点一次停止")

    def _stop_recording(self, key: tuple[str, int]) -> None:
        if self._recording_key != key or self._asr is None:
            return
        self._asr.stop()

    def _on_asr_recording(self, recording: bool) -> None:
        key = self._recording_key
        if key is None:
            return
        window = self._window_for_key(key)
        if window is None:
            return
        window.set_recording(bool(recording), "" if recording else "正在识别…")

    def _on_asr_partial(self, text: str) -> None:
        key = self._recording_key
        window = self._window_for_key(key) if key is not None else None
        if window is not None:
            window.set_partial_transcript(str(text or ""))

    def _on_asr_finished(self, text: str) -> None:
        key = self._recording_key
        self._recording_key = None
        window = self._window_for_key(key) if key is not None else None
        if window is None:
            return
        window.set_partial_transcript("")
        window.set_recording(False)
        auto_send = bool(self._config_get("asr_auto_send", False))
        window.insert_transcript(str(text or ""), auto_send=auto_send)

    def _on_asr_failed(self, reason: str) -> None:
        key = self._recording_key
        self._recording_key = None
        window = self._window_for_key(key) if key is not None else None
        if window is None:
            return
        window.set_partial_transcript("")
        window.set_recording(False, asr_reason_text(reason))

    # ---------------------------------------------------------------- 逐条朗读
    def _speech_port(self):
        ports = getattr(self.host, "ports", None)
        return getattr(ports, "speech", None) if ports is not None else None

    @staticmethod
    def _speech_error_text(error) -> str:
        reason = str(getattr(error, "reason", "") or "")
        return {
            "auth": "语音服务鉴权失败：检查设置 → 语音里的密钥",
            "network": "语音服务网络不可达，稍后再试",
            "timeout": "语音合成超时，稍后再试",
            "rate_limit": "语音请求过于频繁，稍后再试",
            "cache": "语音缓存不可用",
            "protocol": "语音服务返回了无法识别的响应",
        }.get(
            reason,
            "语音不可用：检查免打扰/静音时段或设置 → 语音后端",
        )

    @staticmethod
    def _speech_owner(key: tuple[str, int]) -> str:
        """每个对话窗独立 owner：两个窗口同时朗读时互不 cancel。"""
        return f"chat:{key[0]}:{key[1]}"

    def _speak_reply(self, key: tuple[str, int], text: str) -> None:
        state = self._states.get(key)
        window = state.window if state is not None else None
        if window is None:
            return
        clean = clean_for_speech(text)
        if not clean:
            window.speech_failed("这条回复没有可朗读的文字")
            return
        port = self._speech_port()
        if port is None:
            window.speech_failed("语音不可用：请到设置 → 语音配置后端")
            return
        seq = self._speech_seq.get(key, 0) + 1
        self._speech_seq[key] = seq
        owner = self._speech_owner(key)

        def current() -> bool:
            return self._speech_seq.get(key, 0) == seq

        def live() -> bool:
            return (
                current()
                and state.window is not None
                and state.window.isVisible()
            )

        def call(method, *args) -> None:
            if not current():
                return
            try:
                method(*args)
            except RuntimeError:
                pass

        try:
            cancel = getattr(port, "cancel_owner", None)
            if callable(cancel):
                cancel(owner)
            port.speak(
                SpeechRequest(text=clean),
                owner=owner,
                slot=state.slot,
                guard=live,
                on_done=lambda _result: call(window.speech_started),
                on_finished=lambda _result: call(window.speech_finished),
                on_error=lambda error: call(
                    window.speech_failed, self._speech_error_text(error)
                ),
            )
        except SpeechError as exc:
            window.speech_failed(self._speech_error_text(exc))
        except Exception:  # noqa: BLE001 - 语音失败不能影响文字回答
            logger.debug("chat speech failed", exc_info=True)
            window.speech_failed("语音不可用：请到设置 → 语音配置后端")

    def _stop_speech(self, key: tuple[str, int] | None = None) -> None:
        if key is None:
            return
        self._speech_seq[key] = self._speech_seq.get(key, 0) + 1
        state = self._states.get(key)
        if state is not None and state.window is not None:
            try:
                state.window.speech_finished()
            except RuntimeError:
                pass
        port = self._speech_port()
        cancel = getattr(port, "cancel_owner", None) if port is not None else None
        if callable(cancel):
            try:
                cancel(self._speech_owner(key))
            except Exception:  # noqa: BLE001 - 停止失败不该挡住关窗
                logger.debug("chat speech cancel failed", exc_info=True)

    def _on_closed(self, key: tuple[str, int]) -> None:
        state = self._states.get(key)
        if state is not None:
            self._stop_speech(key)
            self._flush_dsh(state)
            self._save(state)

    def _on_pin_toggled(self, on: bool) -> None:
        config = self._config()
        if config is None:
            return
        try:
            config.set("chat_always_on_top", bool(on))
            config.save()
        except OSError:
            logger.warning("chat pin preference save failed", exc_info=True)

    def _on_dark_toggled(self, dark: bool) -> None:
        config = self._config()
        if config is None:
            return
        try:
            if bool(config.get("chat_dark_mode", False)) != bool(dark):
                config.set("chat_dark_mode", bool(dark))
                config.save()
        except OSError:
            logger.warning("chat dark mode save failed", exc_info=True)

    # ------------------------------------------------------------ 模型切换
    def _model_menu_state(self):
        config = self._config()
        service = model_switch.resolve_chat_service(self.host, config)
        if service is None:
            return model_switch.build_menu_state(self.host, config)
        key = model_switch.model_cache_key(service)
        return model_switch.build_menu_state(
            self.host,
            config,
            cached_models=self._model_lists.get(key, ()),
            loading=key in self._model_loading,
            error=self._model_errors.get(key, ""),
        )

    def _sync_model_states(self) -> None:
        state = self._model_menu_state()
        for chat_state in list(self._states.values()):
            window = chat_state.window
            if window is None:
                continue
            try:
                window.set_model_state(state)
            except RuntimeError:
                logger.debug("chat window is already gone", exc_info=True)

    def _show_model_notice(self, state: _ChatState, message: str) -> None:
        window = state.window
        if window is None:
            return
        try:
            window.show_model_notice(message)
        except (AttributeError, RuntimeError):
            pass

    def _save_model_config(self, state: _ChatState, updates: dict) -> bool:
        config = self._config()
        if config is None:
            return False
        previous = {key: config.get(key) for key in updates}
        changed = False
        for key, value in updates.items():
            if config.get(key) != value:
                config.set(key, value)
                changed = True
        if not changed:
            return True
        try:
            config.save()
        except Exception:  # noqa: BLE001 - 写盘失败要回滚内存并让用户看到
            logger.warning("chat model preference save failed", exc_info=True)
            for key, value in previous.items():
                config.set(key, value)
            self._show_model_notice(state, "模型设置保存失败，请稍后重试")
            return False
        return True

    def _on_model_selected(self, state: _ChatState, model: str) -> None:
        value = str(model or "").strip()
        if self._save_model_config(state, {"ai_model": value}):
            self._sync_model_states()

    def _on_service_selected(self, state: _ChatState, service_id: str) -> None:
        target = str(service_id or "").strip()
        if not target:
            return
        option = model_switch.service_option_for(self.host, self._config(), target)
        if option is None:
            self._show_model_notice(state, "所选 API 服务已不在设置列表中")
            return
        if not self._save_model_config(
            state, {"ai_service": target, "ai_model": ""}
        ):
            return
        self._sync_model_states()
        service = model_switch.resolve_chat_service(self.host, self._config())
        if service is not None:
            key = model_switch.model_cache_key(service)
            if key not in self._model_lists and key not in self._model_errors:
                self._start_model_fetch(service, state=state)

    def _on_model_menu_opened(self, state: _ChatState) -> None:
        service = model_switch.resolve_chat_service(self.host, self._config())
        if service is None:
            self._sync_model_states()
            return
        key = model_switch.model_cache_key(service)
        if key in self._model_lists or key in self._model_errors or key in self._model_loading:
            self._sync_model_states()
            return
        self._start_model_fetch(service, state=state)

    def _on_model_refresh_requested(self, state: _ChatState) -> None:
        service = model_switch.resolve_chat_service(self.host, self._config())
        if service is None:
            self._sync_model_states()
            return
        self._start_model_fetch(service, force=True, state=state)

    def _start_model_fetch(
        self, service, *, force: bool = False, state: _ChatState | None = None
    ) -> None:
        key = model_switch.model_cache_key(service)
        if key in self._model_loading:
            return
        if not force and (key in self._model_lists or key in self._model_errors):
            return
        if force:
            self._model_errors.pop(key, None)
        self._model_loading.add(key)
        self._sync_model_states()
        signals = model_switch.ModelListSignals()
        self._model_signals[key] = signals
        signals.finished.connect(self._on_model_fetch_done)
        api_key = model_switch.api_key_for(self.host, service.service_id)
        worker = model_switch.ModelListWorker(key, service, api_key, signals)
        QThreadPool.globalInstance().start(worker)

    def _on_model_fetch_done(self, payload) -> None:
        try:
            key, ok, value = payload
        except Exception:  # noqa: BLE001 - 非预期载荷直接忽略
            return
        self._model_signals.pop(key, None)
        self._model_loading.discard(key)
        if ok:
            self._model_lists[key] = tuple(str(name) for name in value)
            self._model_errors.pop(key, None)
        else:
            self._model_errors[key] = model_switch.model_error_text(value)
        self._sync_model_states()

    def _open_model_settings(self, state: _ChatState) -> None:
        opener = getattr(self.host, "open_settings", None)
        if not callable(opener):
            return
        window = self._pet_window(state.slot)
        try:
            opener("api", window=window)
        except TypeError:
            try:
                opener("api")
            except Exception:  # noqa: BLE001 - 设置入口失败不拖垮对话窗
                logger.warning("open api settings failed", exc_info=True)
        except Exception:  # noqa: BLE001
            logger.warning("open api settings failed", exc_info=True)

    def _refresh_history(self, state: _ChatState) -> None:
        if state.window is None:
            return
        showing = state.window.is_showing_archived()
        if not showing and bool(getattr(state.session, "archived_at", 0.0)):
            self._load_fallback(state)
        try:
            sessions = state.store.list_sessions(include_archived=showing)
        except OSError:
            sessions = []
        state.window.set_history(sessions, state.session.session_id)
        try:
            state.window.set_trash_count(len(state.store.list_trashed()))
        except OSError:
            pass
