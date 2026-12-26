# -*- coding: utf-8 -*-
"""#452 第 2 点唯一守卫：待答用户消息不进 history（三个 UI 发送点各切一次）。

契约（`pet/chat/prompt.py::PromptBuilder.build_messages` 的 docstring 明说）：传进去的
history **不含**本轮待答用户消息，最后一个 `{'role': 'user'}` 才是本轮输入。切片责任在
调用方，今天三个 UI 发送点各切一次：

* 主聊天窗 ``SessionController._turn_history``（``session.messages[:anchor]``）
* 气泡快速对话 ``QuickChatBubble._send``（``session.messages[:anchor_index]``）
* 拖文件解读 ``FileInterpretController._start``（``session.messages[:-1]``）

任一处漏切，模型看到的就是「[时间] 你好」＋「你好」两条——#452 报告者抓到的形态。
本用例按入口各跑一次真实发送链路，只数一件事：这句待答文本在整份 messages 里出现
**恰好一次**；反例那条钉住另一半——上一轮的用户消息仍在 history 里、且带时间前缀
（切片切的是待答那一条，不是整段历史）。

时序纪律：不猜时序，三个入口都是同步走到 ``service.send``（替身只记录），断言前
不 sleep。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet.chat.models import ChatMessage
from pet.config import Config
from pet.file_interpret import FileInterpretController
from pet.quick_chat import QuickChatBubble
from pet.chat.widgets import ChatWindow
from tests.test_file_interpret import FakeChatService, _FakeWin

#: 本轮待答文本：主聊天窗/气泡直接输入它，文件解读写进被解读的文件正文。
MARKER = "待答标记ABC123"
#: 上一轮用户消息：只用来证明 history 没被整段删掉。
PREVIOUS = "上一轮问题"


class _RecordingService:
    """``ChatService`` 的发送面替身：只记录本轮交给模型的 messages。

    面按 ``SessionController``/``QuickChatBubble`` 真实消费的属性给（``busy`` /
    ``provider`` / ``request_terminal_pending`` / ``invalidate_current_request`` /
    ``stop``），不额外放宽任何产品分支。
    """

    busy = False
    provider = None

    def __init__(self) -> None:
        self.sent: list[list[dict]] = []

    def request_terminal_pending(self, _request_id) -> bool:
        return False

    def invalidate_current_request(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def send(self, messages, _config, request_id=None, *, request_acceptance=None, **_kwargs):
        self.sent.append(messages)
        return request_id or "recorded"


def _qapp():
    return QApplication.instance() or QApplication([])


def _flatten(messages) -> str:
    """整份 messages 的文本（多模态 content 只取文本段）。"""
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
    return "\n".join(parts)


def _only_call(service) -> list[dict]:
    assert len(service.sent) == 1, f"这一轮必须恰好发一次（实际 {len(service.sent)} 次）"
    return service.sent[0]


# ---------------------------------------------------------------- 三个 UI 发送点
def _send_from_main_chat(tmp_path) -> list[dict]:
    """主聊天窗：先落一条上一轮用户消息，再按真实发送链路发本轮那句。"""
    config = Config(tmp_path)
    config.save()
    window = ChatWindow(config, "shenshen")
    service = _RecordingService()
    window.service = service
    try:
        assert window._controller.commit_user_message(PREVIOUS, PREVIOUS), "前提：上一轮消息落库"
        window.input.setPlainText(MARKER)
        window.send_message()
        _qapp().processEvents()
        return _only_call(service)
    finally:
        window.close()
        _qapp().processEvents()


def _send_from_quick_chat(tmp_path) -> list[dict]:
    """气泡快速对话：同一份会话里先有上一轮用户消息。"""
    bubble = QuickChatBubble(Config(base=tmp_path))
    real_service = bubble.service
    service = _RecordingService()
    try:
        synced, _absorbed, accepted = bubble.store.append_messages_with_status(
            bubble.session, [ChatMessage("user", PREVIOUS)], isolate_corrupt=False)
        assert accepted, "前提：上一轮消息落库"
        bubble.session = synced
        bubble.service = service
        bubble.input.setText(MARKER)
        bubble._send()
        _qapp().processEvents()
        return _only_call(service)
    finally:
        bubble.service = real_service
        bubble.close()
        _qapp().processEvents()


def _send_from_file_interpret(tmp_path) -> list[dict]:
    """拖文件解读：待答消息就是带文件正文的那条 user 消息（每次起新会话）。"""
    win = _FakeWin(tmp_path)
    service = FakeChatService()
    controller = FileInterpretController(win, service_factory=lambda: service)
    note = tmp_path / "note.md"
    note.write_text(f"文件正文 {MARKER}", encoding="utf-8")
    controller._start([note])
    _qapp().processEvents()
    assert len(service.sent) == 1, f"这一轮必须恰好发一次（实际 {len(service.sent)} 次）"
    return service.sent[0][0]


_SENDER_IDS = ("main-chat", "quick-chat", "file-interpret")
_SENDERS = (_send_from_main_chat, _send_from_quick_chat, _send_from_file_interpret)


@pytest.mark.parametrize("sender", _SENDERS, ids=_SENDER_IDS)
def test_pending_user_message_enters_the_prompt_exactly_once(tmp_path, sender):
    """三个入口都只把本轮待答文本交出去一次。

    漏切的形态不是"少了一句话"，而是同一句出现两遍（历史里带时间前缀的那条 +
    末尾那条原文），模型因此把用户的话当成说过两次、再答两遍。
    """
    _qapp()
    messages = sender(tmp_path)

    text = _flatten(messages)
    assert text.count(MARKER) == 1, (
        f"待答文本必须恰好出现一次（实际 {text.count(MARKER)} 次）：\n{text}"
    )


def test_the_previous_user_message_still_rides_along_with_its_time_stamp(tmp_path):
    """反例：切掉的是待答那一条，history 里上一轮的用户消息照旧带时间前缀发出。"""
    _qapp()
    messages = _send_from_main_chat(tmp_path)

    user_turns = [m["content"] for m in messages if m["role"] == "user"]
    assert len(user_turns) == 2, f"两条用户消息：history 一条 + 本轮一条（实际 {user_turns}）"
    stamped, pending = user_turns
    assert stamped.startswith("[") and stamped.endswith(PREVIOUS), (
        f"history 里的用户消息必须带时间前缀（实际 {stamped!r}）"
    )
    assert pending == MARKER, f"本轮输入是原文、不加前缀（实际 {pending!r}）"
