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
