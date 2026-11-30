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
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.chat.agent_tools import agent_registry  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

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


def _dialog(panel):
    assert _wait_until(lambda: panel.pending_confirmation_dialog() is not None), (
        "等了 5 秒也没弹出确认卡")
    app.processEvents()
    return panel.pending_confirmation_dialog()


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
    dialog = _dialog(panel)
    QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
    assert _wait_until(lambda: panel.pending_confirmation_dialog() is None)
    _pump_deferred()


def _undo_done(panel, marker: str = "撤回了") -> bool:
    """等后台那次撤回真的回来（回执上屏 = 收尾跑完了）。"""
    return _wait_until(lambda: marker in panel.state_text())


# ---------------------------------------------------------------- 1. 撤回成功
def test_slash_undo_asks_through_the_exec_confirm_card_and_restores_the_files(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        count = panel._finish_turn_rewind(
            None, turn_id=str(plan.user_message.message_id))
        assert count == 4, "源删掉 + 目标新建各算一处，另加新增与覆盖"

        _undo(panel)
        dialog = _dialog(panel)
        from pet.chat.exec_confirm import ExecConfirmDialog

        assert isinstance(dialog, ExecConfirmDialog), "危险动作必须复用那张确认卡"
        _allow(panel)

        assert _undo_done(panel), panel.state_text()
        assert not (workspace / "报告.md").exists(), "这一轮新建的文件要撤掉"
        assert _read(workspace / "配置.txt") == "改前的配置\n"
        assert _read(workspace / "旧稿.txt") == "会被搬走的旧稿\n"
        assert not (workspace / "归档" / "旧稿.txt").exists()
        assert "撤回了 4 处" in panel.state_text(), panel.state_text()
        assert service.sent == [], "本地命令不许进模型"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2/3. 无改动 / 取消
def test_slash_undo_says_there_is_nothing_to_undo_and_does_not_ask(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _seed_turn(panel, "只是聊了两句")
        _undo(panel)
        assert panel.pending_confirmation_dialog() is None, "没东西可撤就不许弹确认框"
        notice = panel.conversation_body.findChild(object, "assistant-rewind-notice")
        assert notice is not None and "没有改动过文件" in notice.text(), panel.state_text()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_undo_cancelled_changes_nothing(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        _undo(panel)
        dialog = _dialog(panel)
        QTest.mouseClick(dialog.deny_button, Qt.MouseButton.LeftButton)
        assert _wait_until(lambda: panel.pending_confirmation_dialog() is None)
        _pump_deferred()
        assert _read(workspace / "配置.txt") == "改后的配置\n", "取消之后文件不变"
        assert (workspace / "报告.md").exists()
        assert "没有撤回" in panel.state_text(), panel.state_text()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 失败分因
def test_slash_undo_explains_an_external_change_instead_of_claiming_success(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        _write(workspace / "配置.txt", "用户后来又手改了一行\n")
        _undo(panel)
        _allow(panel)
        assert _wait_until(
            lambda: rewind_mod.REASONS[rewind_mod.CODE_TARGET_CHANGED]
            in panel.state_text()), panel.state_text()
        state = panel.state_text()
        assert rewind_mod.REASONS[rewind_mod.CODE_TARGET_CHANGED] in state, state
        assert _read(workspace / "配置.txt") == "用户后来又手改了一行\n"
        # 其余几条照样撤回去了：部分成功必须如实说
        assert _read(workspace / "旧稿.txt") == "会被搬走的旧稿\n"
        assert not (workspace / "报告.md").exists()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_undo_refuses_an_unsettled_turn_without_asking(tmp_path):
    """未收口（崩在写与收口之间）：直说原因，不弹卡、不猜。"""
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        target = _write(workspace / "half.txt", "改前\n")
        session_id = str(panel.session.session_id)
        _seed_turn(panel, "崩掉的那一轮", message_id="t-crash")
        sink = rewind_mod.TurnRewind(cfg, session_id, "t-crash")
        sink.capture([target])
        _write(target, "崩之后的样子\n")     # 没有 settle：模拟进程被杀

        _undo(panel)
        assert panel.pending_confirmation_dialog() is None, "撤不回来就别问"
        notice = panel.conversation_body.findChild(object, "assistant-rewind-notice")
        assert notice is not None
        assert rewind_mod.REASONS[rewind_mod.CODE_UNVERIFIED] in notice.toolTip(), notice.toolTip()
        assert _read(target) == "崩之后的样子\n"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_undo_reports_an_evicted_snapshot_instead_of_crashing(tmp_path, monkeypatch):
    """快照被淘汰：明确「不可恢复」，同样不弹卡、不崩。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    monkeypatch.setattr(rewind_mod, "MAX_TURNS", 2)
    try:
        session_id = str(panel.session.session_id)
        target = _write(workspace / "gone.txt", "最早的改前\n")
        oldest = rewind_mod.TurnRewind(cfg, session_id, "t-00")
        oldest.capture([target])
        oldest.settle(close=True)
        # 后面再来三轮：保留窗口只剩 2 个回合，最旧那一轮（t-00）整轮淘汰
        for index in (1, 2, 3):
            sink = rewind_mod.TurnRewind(cfg, session_id, f"t-0{index}")
            sink.capture([_write(workspace / f"pad-{index}.txt", "x\n")])
            sink.settle(close=True)
        assert [item.code for item in rewind_mod.list_changes(
            cfg, session_id, "t-00")] == [rewind_mod.CODE_EVICTED]
        _seed_turn(panel, "早就被淘汰的那一轮", message_id="t-00")

        _undo(panel)
        assert panel.pending_confirmation_dialog() is None
        notice = panel.conversation_body.findChild(object, "assistant-rewind-notice")
        assert notice is not None
        assert rewind_mod.REASONS[rewind_mod.CODE_EVICTED] in notice.toolTip(), notice.toolTip()
        assert _read(target) == "最早的改前\n"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_undo_waits_while_a_turn_is_running(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _seed_turn(panel, "跑着的那一轮")
        panel._busy = True
        _undo(panel)
        assert panel.pending_confirmation_dialog() is None
        notice = panel.conversation_body.findChild(object, "assistant-rewind-notice")
        assert notice is not None and "还在跑" in notice.text(), panel.state_text()
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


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


def test_the_turn_card_entry_runs_the_same_undo(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        bubble = panel._add_bubble(cards_mod.ROLE_ASSISTANT)
        count = panel._finish_turn_rewind(
            bubble, turn_id=str(plan.user_message.message_id))
        assert count == 4
        assert bubble.rewind_visible(), "这一轮真改过文件，卡上要有入口"

        bubble.rewind_button.click()
        _pump_deferred()
        _allow(panel)
        assert _undo_done(panel), panel.state_text()
        assert _read(workspace / "配置.txt") == "改前的配置\n"
        assert not bubble.rewind_visible(), "撤完入口就该收起来"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_undo_is_bound_to_the_panel_command_surface(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        registry = panel.command_registry()
        assert registry.get("undo") is not None
        assert "undo" not in registry.unbound(), "面板必须把 /undo 接上"
        spec = registry.get("undo")
        assert spec.title in commands_mod.render_help(registry)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_finished_turn_settles_its_snapshot_so_the_entry_is_usable(tmp_path):
    """终态那一步真的收口：`/undo` 能直接撤，不需要用户再做别的。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        bubble = panel._add_bubble(cards_mod.ROLE_ASSISTANT)
        panel._finish_turn_rewind(bubble, turn_id=str(plan.user_message.message_id))
        changes = rewind_mod.list_changes(
            cfg, str(panel.session.session_id), str(plan.user_message.message_id))
        assert changes and all(change.restorable for change in changes), changes
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_roleplay_session_has_no_rewind_at_all(tmp_path):
    """回退是**助手命名空间**的能力：角色扮演/普通 AI 的会话连落点都不该有。

    判据必须是"enabled=False"，不是"建了一个永远空的目录"——后者会让 `/undo` 在
    角色会话里也弹一句"没有快照"的话术，而那里根本不该有这件事。
    """
    from pet.chat.models import ChatSession

    panel, _service, cfg = _panel(tmp_path)
    try:
        panel.session = ChatSession(
            session_id="s-role", character_id="some-role",
            provider_id="p", system_prompt="")
        panel.session.messages.append(
            ChatMessage("user", "角色扮演一句", message_id="t-role"))
        assert panel._rewind_for("t-role") is None
        assert panel.rewind_precheck("t-role") == "还没有可以撤回的一轮"
        assert [path for path in Path(cfg.dir).rglob("rewind") if path.is_dir()] == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
