# -*- coding: utf-8 -*-
"""进程级「回复完成」广播的**范围**（4.5.0 终审阻断 B）。

``ChatService._finished`` 对每个 completed 回复做一次进程级广播：AI 回复朗读
（``pet/chat_reply_voice.py``）与灵动岛事件动效/预览
（``AppShell._on_global_chat_finished``）都只订阅这一个口。助手面板用的是**同一个**
``ChatService`` 实现，于是开朗读时助手任务的正文会被念出来，也会把岛上的 AI 预览
顶掉。

这里用**真** ``ChatService._finished`` 分发 + 真注册的监听器钉住三件事：

1. 默认策略不变（AI 三前端逐字节一致）：AI 回复照常广播到朗读与岛监听；
2. 助手面板的 service 显式关掉广播：上面两个监听器收不到任务正文；
3. 关广播不丢东西：助手自己的 ``finished`` 信号、会话落盘、档 B 记忆提炼照常。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.app import AppShell  # noqa: E402
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.chat import memory_extract as me  # noqa: E402
from pet.chat.models import ProviderConfig  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.chat_reply_voice import ChatReplyReader  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

AI_REPLY = "AI 的回复。"
TASK_REPLY = "任务正文：已经改完 3 个文件。"


def _pump_until(predicate, budget: float = 20.0) -> bool:
    """真 worker 线程 + QueuedConnection：按谓词轮询，宽预算（CI runner 更慢）。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _ReplyProvider:
    """一次性回复提供者（不联网）：`stream` 是生成器，与真 provider 同形状。"""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list = []

    def stream(self, messages, config, cancel, **_kw):
        self.calls.append(messages)
        yield self.reply


def _provider_config() -> ProviderConfig:
    return ProviderConfig(provider_id="fake")


def _complete_once(service: ChatService, reply: str) -> None:
    """把一只真 ChatService 跑完一轮（等它的 finished 真正发出来）。"""
    service.provider = _ReplyProvider(reply)
    seen: list = []
    service.finished.connect(lambda _rid, text: seen.append(text))
    service.send([{"role": "user", "content": "说点什么"}], _provider_config(),
                 request_id="r-ai")
    assert _pump_until(lambda: seen), "AI 回复没有完成（真 ChatService 没走到 _finished）"
    assert seen[-1] == reply
    assert service.accept_finished("r-ai")


class _Spoken:
    """朗读接收端：`channel_idle` 恒空闲，`schedule` 不重排，只收第一句。"""

    def __init__(self) -> None:
        self.lines: list = []

    def reader(self) -> ChatReplyReader:
        return ChatReplyReader(
            speak=self.lines.append,
            channel_idle=lambda: True,
            enabled=lambda: True,
            schedule=lambda _ms, _fn: None,
        )


def _make_shell(tmp_path) -> AppShell:
    """最小 AppShell 宿主（与 `tests/test_island_shell_wiring.py` 同一形状）。"""
    cfg = Config(base=tmp_path)
    cfg.set("dynamic_island", {"enabled": True, "x": 400, "y": 300})
    shell = AppShell.__new__(AppShell)
    shell.config = cfg
    shell.island = None
    shell.island_collision = None
    shell.island_chat = None
    shell.instance = None
    shell._instances = []
    # 岛气泡与预览支路不在本文件射程内：直接判不可用，只留 set_last_message/notify_event
    shell.enable_chat = False
    return shell


def _teardown_shell(shell) -> None:
    try:
        body = getattr(shell, "island_collision", None)
        if body is not None:
            body.stop()
    finally:
        island = getattr(shell, "island", None)
        if island is not None:
            island.hide()
            island.deleteLater()
        ChatService.unregister_global_finished(shell._on_global_chat_finished)
        app.processEvents()


def _assistant_panel(cfg) -> AssistantPanel:
    """真助手面板（真 ChatService），provider 换成不联网的替身。"""
    panel = AssistantPanel(cfg)
    panel.service.provider = _ReplyProvider(TASK_REPLY)
    return panel


def _run_assistant_turn(panel: AssistantPanel) -> None:
    panel.set_input_text("帮我改三个文件")
    panel.send_message()
    assert _pump_until(lambda: panel.state_text() == "完成"), panel.state_text()


# ------------------------------------------------------------ 广播范围（真分发）
def test_ai_completion_broadcasts_to_voice_and_island_listeners(tmp_path):
    """默认策略不变：AI 回复照常进朗读、照常进岛监听。"""
    spoken = _Spoken()
    reader = spoken.reader()
    heard: list = []
    ChatService.register_global_finished(heard.append)
    ai = ChatService()
    try:
        assert reader.start() is True
        _complete_once(ai, AI_REPLY)
        assert heard == [AI_REPLY]
        assert spoken.lines and spoken.lines[0] == AI_REPLY
    finally:
        reader.stop()
        ChatService.unregister_global_finished(heard.append)
        ai.shutdown()


def test_assistant_completion_skips_global_broadcast_but_still_extracts(tmp_path, monkeypatch):
    """助手完成不进全局广播，但自己的信号/落盘/记忆提炼一样不少。"""
    captured: list[dict] = []
    monkeypatch.setattr(me, "schedule_extraction",
                        lambda **kw: captured.append(kw) or True)

    spoken = _Spoken()
    reader = spoken.reader()
    heard: list = []
    ChatService.register_global_finished(heard.append)
    ai = ChatService()
    panel = None
    try:
        assert reader.start() is True
        _complete_once(ai, AI_REPLY)
        assert heard == [AI_REPLY] and spoken.lines == [AI_REPLY]

        panel = _assistant_panel(Config(base=tmp_path))
        assert panel.service is not ai, "助手必须用自己的 ChatService 实例"
        _run_assistant_turn(panel)

        # ① 全局广播一条都没多收（朗读不会被任务正文顶掉）
        assert heard == [AI_REPLY], f"助手正文进了进程级广播：{heard}"
        assert spoken.lines == [AI_REPLY], f"助手正文被念了出来：{spoken.lines}"
        # ② 助手自己的 finished 终态与落盘照常
        from pet.assistant import session as asst_session

        store = asst_session.store(panel.config)
        store.flush()
        saved = store.load(panel.session.session_id, asst_session.character_id())
        assert saved is not None
        assert [m.role for m in saved.messages] == ["user", "assistant"]
        assert saved.messages[-1].content == TASK_REPLY
        # ③ 档 B 记忆提炼照常被调用（hook 挂在关了广播的那个 service 上）
        assert captured and captured[-1]["feature_id"] == "assistant"
        assert captured[-1]["reply_text"] == TASK_REPLY
    finally:
        if panel is not None:
            panel.deleteLater()
            app.processEvents()
        reader.stop()
        ChatService.unregister_global_finished(heard.append)
        ai.shutdown()


def test_assistant_panel_turns_off_the_broadcast_explicitly(tmp_path):
    """关广播是**显式策略**：默认开、助手关，注入的 service 也一样关。"""
    default_service = ChatService()
    try:
        assert default_service.broadcast_finished is True
    finally:
        default_service.shutdown()

    own = _assistant_panel(Config(base=tmp_path))
    try:
        assert own.service.broadcast_finished is False
    finally:
        own.deleteLater()
        app.processEvents()

    injected = ChatService()
    panel = AssistantPanel(Config(base=tmp_path), service=injected)
    try:
        assert injected.broadcast_finished is False, "注入的 service 也是助手的，必须关广播"
    finally:
        panel.deleteLater()
        app.processEvents()


# ------------------------------------------------------------ 灵动岛预览
def test_island_preview_keeps_the_ai_reply_when_the_assistant_finishes(tmp_path):
    """岛上的「最近消息」属于 AI 对话：助手任务的正文不许顶掉它。"""
    shell = _make_shell(tmp_path)
    shell._sync_dynamic_island()
    ChatService.register_global_finished(shell._on_global_chat_finished)
    ai = ChatService()
    panel = None
    try:
        _complete_once(ai, AI_REPLY)
        assert shell.island._last_message == AI_REPLY, "AI 回复没有进岛（基线不成立）"

        panel = _assistant_panel(shell.config)
        _run_assistant_turn(panel)
        assert shell.island._last_message == AI_REPLY, (
            f"助手任务正文顶掉了岛的 AI 预览：{shell.island._last_message!r}"
        )
    finally:
        if panel is not None:
            panel.deleteLater()
            app.processEvents()
        ai.shutdown()
        _teardown_shell(shell)
