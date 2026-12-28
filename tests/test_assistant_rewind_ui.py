# -*- coding: utf-8 -*-
"""`/undo` 的**界面层**：确认卡、回执文案、失败分因、回合卡上的撤回入口。

内核与接线在 `tests/test_assistant_rewind_wiring.py`（写侧捕获、收口、恢复的红线）。
这一族只盯用户能看见的那一层：

1. `/undo` 真的把这一轮改过的文件撤回改前，并给出「撤回了 N 处」；
2. 没有改动时**不弹确认卡**、直说没有可撤的（用户不喜欢动不动弹确认框）；
3. 危险动作走 `pet/chat/exec_confirm` 那张卡（与 `/clear` 同一张，不另造）；
4. 失败**分因**：外部改动 / 快照淘汰 / 未收口 各说各的，不混成一句「失败了」；
5. 撤回的入口在回合卡上（失败与完成都在），而且只有这一轮真改过文件才出现；
6. 所有命令路径都**不进模型**（`service.sent` 必须还是空）。

**撤回在后台跑**（P11）：`restore()` 一棵 500 文件的目录实测约 2 s，所以起手只返回
「正在撤回…」，回执与磁盘状态都在 worker 回来之后才成立——这一族的每条断言都靠
`_wait_until`（预算 5 s）等它，**不是** `_pump_deferred()` 之后立刻断言（那只是三次
`processEvents`，等不到一条 worker 线程）。那条"界面不冻"的红线在
`tests/test_assistant_rewind_offthread.py`（活性探针 + 500 文件目录）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import commands as commands_mod  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.chat.agent_tools import agent_registry  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.assistant_qt_support import wait_for_command_card, wait_for_command_decision  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具
def _wait_until(predicate, budget: float = 5.0) -> bool:
    import time

    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "ws"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _seed_turn(panel, text: str = "改三个文件", *, message_id: str = "") -> ChatMessage:
    """往当前会话里放一条真实用户消息（= 一个回合的身份）。"""
    message = ChatMessage("user", text) if not message_id else ChatMessage(
        "user", text, message_id=message_id)
    panel.session.messages.append(message)
    panel.store.save(panel.session)
    return message


def _turn_with_three_files(cfg, panel, workspace):
    """真跑一个助手回合：`prepare_turn` 装配 → 三次写工具（新增/覆盖/删除）。"""
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    _write(workspace / "配置.txt", "改前的配置\n")
    _write(workspace / "旧稿.txt", "会被搬走的旧稿\n")
    plan = turn_mod.prepare_turn(cfg, user_text="改三个文件", session=panel.session)
    panel.session.messages.append(plan.user_message)
    panel.store.save(panel.session)
    registry = agent_registry(plan.runtime)
    assert registry.run("fs_write", {
        "path": "报告.md", "content": "# 本轮新写的报告\n"}).ok
    assert registry.run("fs_write", {
        "path": "配置.txt", "content": "改后的配置\n"}).ok
    assert registry.run("fs_move", {
        "source": "旧稿.txt", "target": "归档/旧稿.txt"}).ok
    return plan


def _undo(panel):
    panel.set_input_text("/undo")
    panel.send_message()
    _pump_deferred()


def _allow(panel):
    dialog = wait_for_command_card(panel)
    QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
    wait_for_command_decision(panel)
    assert panel.pending_confirmation_dialog() is None
    _pump_deferred()


def _undo_done(panel, marker: str = "撤回了") -> bool:
    """等后台那次撤回真的回来（回执上屏 = 收尾跑完了）。"""
    return _wait_until(lambda: marker in panel.state_text())


# ---------------------------------------------------------------- 5. 卡上的入口
def test_the_card_shows_the_rewind_entry_only_when_the_turn_changed_files():
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT)
    try:
        bubble.set_state(cards_mod.STATE_DONE)
        assert not bubble.rewind_visible(), "没改过文件就不许摆一个按钮"
        bubble.set_rewind_available("t-1", 0)
        assert not bubble.rewind_visible()
        bubble.set_rewind_available("t-1", 3)
        assert bubble.rewind_visible()
        assert bubble.rewind_target() == "t-1"
        assert "撤销" in bubble.rewind_button.text()
        bubble.set_rewind_available("t-1", 0)
        assert not bubble.rewind_visible(), "撤回之后入口要收起来"
    finally:
        bubble.deleteLater()
        _pump_deferred()
