# -*- coding: utf-8 -*-
"""命令审计剩余缺陷（B1/B2/B3/B5/B8/B9/B12）的行为回归。"""
from __future__ import annotations

import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.assistant import turn_journal  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.assistant.problem_notice import PROBLEM_REWIND  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.assistant_qt_support import (  # noqa: E402
    wait_for_command_card,
    wait_for_command_decision,
    wait_for_qt,
)
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


class _BlockingSink:
    """后台 restore 停在屏障上；带一份真实的成功报告。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def restore(self):
        self.entered.set()
        self.release.wait(8.0)
        return rewind_mod.RestoreReport(
            ok=True,
            results=(rewind_mod.RestoreResult(
                path="a.txt", status=rewind_mod.STATUS_RESTORED),),
            restored=1,
        )


class _CancellableSink(_BlockingSink):
    def __init__(self):
        super().__init__()
        self.cancel_called = False

    def cancel(self):
        self.cancel_called = True


def _finish_turn(panel, service, rid, text="完成"):
    service.finished.emit(rid, text)
    app.processEvents()
    _pump_deferred()


def _send_old_turn(panel, service, text):
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    _finish_turn(panel, service, rid)
    return rid


# ---------------------------------------------------------------- B1


def test_stop_command_cancels_a_background_undo_job(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    sink = _CancellableSink()
    panel._rewind_for = lambda turn: sink
    try:
        said = panel.undo_turn("turn-1")
        assert said.startswith("正在撤回"), said
        assert sink.entered.wait(5.0), "后台撤回没有开跑"

        panel.set_input_text("/stop")
        panel.send_message()
        _pump_deferred()

        assert sink.cancel_called is True, "/stop 没有停掉后台撤回"
        assert "没在跑" not in panel.state_text(), panel.state_text()
        assert service.sent == []

        sink.release.set()
        assert wait_for_qt(lambda: panel._undo_job is None, 5.0), panel.state_text()
        assert "撤回了 1 处" in panel.state_text(), panel.state_text()
    finally:
        sink.release.set()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_runtime_busy_includes_undo_for_commands_new_select_and_clear(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    panel.session.messages.append(ChatMessage("user", "保留我"))
    panel.store.save(panel.session)
    other = session_view.new_session(cfg)
    other.messages.append(ChatMessage("user", "另一条"))
    panel.store.save(other)
    panel.refresh_sessions()
    sink = _CancellableSink()
    panel._rewind_for = lambda turn: sink
    try:
        panel.undo_turn("turn-1")
        assert sink.entered.wait(5.0)

        assert panel._command_state().busy is True, "撤销在跑时命令面还报空闲"
        assert panel.new_session_disabled_reason(), "新对话按钮在撤销期间没有禁用"
        first_id = panel.current_session_id()
        before = [m.content for m in panel.session.messages]

        panel.set_input_text("/new")
        panel.send_message()
        _pump_deferred()
        assert panel.current_session_id() == first_id
        assert panel.new_session_disabled_reason() in panel.state_text()

        panel.set_input_text("/clear")
        panel.send_message()
        _pump_deferred()
        assert panel.pending_confirmation_dialog() is None, "撤销期间 /clear 不许弹确认卡"
        assert [m.content for m in panel.session.messages] == before

        assert panel.new_session() is False
        assert panel.current_session_id() == first_id
        assert panel.select_session(other.session_id) is False
        assert panel.current_session_id() == first_id
        said = panel.clear_current_conversation()
        assert "撤回" in said or "等" in said, said
        assert [m.content for m in panel.session.messages] == before
        assert service.sent == []
    finally:
        sink.release.set()
        wait_for_qt(lambda: panel._undo_job is None, 5.0)
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_late_undo_receipt_never_writes_into_a_switched_session(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    sink = _BlockingSink()
    panel._rewind_for = lambda turn: sink
    try:
        panel.undo_turn("turn-old")
        assert sink.entered.wait(5.0)

        other = session_view.new_session(cfg)
        other.messages.append(ChatMessage("user", "新会话的一句话"))
        panel.session = other
        panel._load_session()
        _pump_deferred()
        assert panel.current_session_id() == other.session_id

        sink.release.set()
        assert wait_for_qt(lambda: panel._undo_job is None, 5.0)
        _pump_deferred()

        assert "撤回了" not in panel.state_text(), (
            f"旧会话的撤回回执写进了新会话：{panel.state_text()!r}")
        assert PROBLEM_REWIND not in panel._problems
        assert "撤回了" not in panel.attachment_notice_text()
        assert service.sent == []
    finally:
        sink.release.set()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- B2


def test_remember_during_a_turn_does_not_touch_memory_session_or_attachments(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    doc = tmp_path / "笔记.txt"
    doc.write_text("内容", encoding="utf-8")
    rid = ""
    try:
        panel.set_input_text("正在跑的一轮")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        app.processEvents()
        assert panel._busy is True
        assert panel.add_attachments([doc]) == [doc]

        session_before = panel.session
        messages_before = [(m.role, m.content) for m in session_before.messages]
        bubbles_before = len(panel._bubbles)
        memory_before = session_view.memory(cfg).load()

        panel.set_input_text("/remember 我的周报都放桌面")
        panel.send_message()
        _pump_deferred()

        assert session_view.memory(cfg).load() == memory_before, "回合中 /remember 写了记忆"
        assert panel.session is session_before, "回合中 /remember 换了会话对象"
        assert [(m.role, m.content) for m in panel.session.messages] == messages_before
        assert panel.attachment_paths == [doc], "回合中 /remember 清了附件"
        assert len(panel._bubbles) == bubbles_before, "回合中 /remember 往主线加了气泡"
        state = panel.state_text()
        assert "已记下" not in state, state
        assert "还在" in state or "等它" in state, state
        assert len(service.sent) == 1, "这条命令被当成模型请求发了出去"
    finally:
        if rid:
            _finish_turn(panel, service, rid)
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- B3 / B12


def test_old_engine_retry_and_model_history_skip_local_command_messages(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _send_old_turn(panel, service, "第一轮真话")
        assert len(service.sent) == 1

        panel.set_input_text("/remember 我的周报都放桌面")
        panel.send_message()
        _pump_deferred()
        assert service.sent and len(service.sent) == 1, "/remember 不许进模型"

        command_msgs = [m for m in panel.session.messages if m.origin == "command"]
        assert any(m.content == "/remember 我的周报都放桌面" for m in command_msgs), (
            "本地命令消息没有真实 origin / 没有按原始命令入历史")

        assert panel.retry_last_turn() is True
        assert len(service.sent) == 2
        request = service.sent[-1][0]
        rendered = [
            str(item.get("content") if isinstance(item, dict) else getattr(item, "content", ""))
            for item in request
        ]
        joined = "\n".join(rendered)
        assert "/remember" not in joined, "重试把 /remember 原文发给模型"
        assert "好，我记住了" not in joined, "命令回复进了模型历史"
        assert panel.last_user_text() == "第一轮真话"
        last_user = [item for item in request if isinstance(item, dict)
                     and item.get("role") == "user"][-1]
        assert last_user["content"] == "第一轮真话"

        rid2 = service.sent[-1][2]
        service.started.emit(rid2)
        _finish_turn(panel, service, rid2)

        panel.set_input_text("下一句正常话")
        panel.send_message()
        _pump_deferred()
        request = service.sent[-1][0]
        joined = "\n".join(
            str(item.get("content") if isinstance(item, dict) else getattr(item, "content", ""))
            for item in request)
        assert "/remember" not in joined
        assert "好，我记住了" not in joined
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_harness_retry_and_history_skip_local_command_messages(tmp_path):
    from tests.test_assistant_harness_attachments import (
        _panel as _harness_panel,
        _release as _release_harness_panel,
        _terminal_view,
    )

    panel, lane, fake, _workspace = _harness_panel(tmp_path)
    try:
        panel.set_input_text("第一轮真话")
        panel.send_message()
        assert len(fake.turns) == 1
        lane.on_terminal(_terminal_view(lane))
        _pump_deferred()

        panel.set_input_text("/remember 我的周报都放桌面")
        panel.send_message()
        _pump_deferred()
        assert len(fake.turns) == 1, "/remember 进了 Harness 模型回合"
        assert any(m.origin == "command" and m.content.startswith("/remember")
                   for m in panel.session.messages)

        panel.set_input_text("第二轮真话")
        panel.send_message()
        assert len(fake.turns) == 2
        context = fake.turns[-1].kwargs["context"]
        assert "/remember" not in context.text
        assert "好，我记住了" not in context.history
        assert "我的周报都放桌面" not in context.history
        lane.on_terminal(_terminal_view(lane))
        _pump_deferred()

        panel.set_input_text("/help")
        panel.send_message()
        _pump_deferred()
        lane._last = None  # 例如重开历史页后：只能从气泡/持久化消息找上一句
        assert panel.retry_last_turn() is True
        submitted = [turn.text for turn in fake.turns]
        assert all("/help" not in text and "/remember" not in text for text in submitted), submitted
        assert fake.turns[-1].text == "第二轮真话", submitted
    finally:
        _release_harness_panel(panel)


def test_help_persists_original_command_with_origin_and_never_reaches_model(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _send_old_turn(panel, service, "真实上一句")
        assert len(service.sent) == 1

        panel.set_input_text("/help")
        panel.send_message()
        _pump_deferred()
        assert panel.state_text() == "帮助"
        assert service.sent and len(service.sent) == 1

        users = [b for b in panel._bubbles if b.role == "user"]
        assert users and users[-1].text() == "/help"
        assert users[-1].surface.property("origin") == "command"
        reply = panel._bubbles[-1]
        assert reply.role == "assistant"
        assert reply.surface.property("origin") == "command"
        help_text = reply.text()
        assert "这些命令都在输入框里用" in help_text

        panel.store.flush(timeout=5)
        loaded = panel.store.load(
            panel.current_session_id(), session_view.character_id())
        assert loaded is not None
        pairs = [(m.role, m.content, m.origin) for m in loaded.messages]
        assert ("user", "/help", "command") in pairs, pairs
        assert any(role == "assistant" and content == help_text and origin == "command"
                   for role, content, origin in pairs), pairs

        panel._load_session()
        _pump_deferred()
        users = [b for b in panel._bubbles if b.role == "user"]
        assert users and users[-1].text() == "/help"
        assert users[-1].surface.property("origin") == "command"
        assert panel._bubbles[-1].surface.property("origin") == "command"

        sheet = panel.styleSheet()
        assert 'QFrame#assistant-bubble[origin="command"]' in sheet, (
            "QSS 没有可消费的 origin=command 规则")

        assert panel.retry_last_turn() is True
        assert len(service.sent) == 2
        request = service.sent[-1][0]
        non_system = [
            item for item in request
            if isinstance(item, dict) and item.get("role") != "system"
        ]
        joined = "\n".join(str(item.get("content", "")) for item in non_system)
        assert "/help" not in joined
        assert "这些命令都在输入框里用" not in joined
        users_in_request = [item for item in non_system if item.get("role") == "user"]
        assert users_in_request and users_in_request[-1]["content"] == "真实上一句"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- B5


def test_workspace_command_uses_workspace_facts_not_legacy_key_or_dead_settings(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_root", "D:/旧键不能信")
        real = turn_mod.WorkspaceFacts(
            write_root=str(tmp_path / "真实工作区"),
            exec_root=str(tmp_path / "真实工作区"),
            fs_roots=(), extra_roots=(), writable=True, restart_pending=False)
        panel.workspace_facts_now = lambda: real
        before = repr(cfg.data)

        panel.set_input_text("/workspace")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert str(tmp_path / "真实工作区") in said, said
        assert "旧键不能信" not in said, said
        assert "位置 › 写入目录" not in said, said
        assert "顶栏" in said and "工作区" in said, said
        assert repr(cfg.data) == before
        assert service.sent == []

        pending = turn_mod.WorkspaceFacts(
            write_root=str(tmp_path / "新目录"),
            exec_root=str(tmp_path / "旧目录"),
            fs_roots=(), extra_roots=(), writable=True, restart_pending=True)
        panel.workspace_facts_now = lambda: pending
        panel.set_input_text("/workspace")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert str(tmp_path / "旧目录") in said and "重启" in said, said

        readonly = turn_mod.WorkspaceFacts(writable=False)
        panel.workspace_facts_now = lambda: readonly
        panel.set_input_text("/workspace")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert "只读" in said or "关闭" in said, said
        assert "旧键不能信" not in said
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- B8


def test_failed_undo_precheck_clears_pending_card_turn_for_later_manual_undo(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    try:
        panel.session.messages.append(ChatMessage("user", "旧的一轮", message_id="t-old"))
        panel.session.messages.append(ChatMessage("user", "新的一轮", message_id="t-new"))
        session_id = panel.current_session_id()
        sink = rewind_mod.TurnRewind(cfg, session_id, "t-new")
        assert sink.capture([target]).ok
        target.write_text("after\n", encoding="utf-8")
        assert sink.settle([target]).ok
        sink.close()

        panel._on_rewind_requested("t-old")
        _pump_deferred()
        assert panel.pending_confirmation_dialog() is None
        assert panel._pending_rewind_turn == "", (
            "预检拒绝后待办回合没有清掉")
        assert panel._undo_target_turn() == "t-new"

        panel.set_input_text("/undo")
        panel.send_message()
        _pump_deferred()
        assert panel._confirm_pending is not None, (
            f"后续手动 /undo 没有指向最近一轮：{panel.state_text()!r}")
        card = wait_for_command_card(panel, budget=10)
        QTest.mouseClick(card.deny_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert "没有撤回" in panel.state_text(), panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- B9


def test_new_command_reports_draft_save_failure_instead_of_success(tmp_path, monkeypatch):
    panel, _service, _cfg = _panel(tmp_path)
    doc = tmp_path / "笔记.txt"
    doc.write_text("内容", encoding="utf-8")
    try:
        assert panel.add_attachments([doc]) == [doc]
        first = panel.current_session_id()
        store = panel._draft_store()
        assert store is not None
        real = turn_journal._supplement_write
        attempts = []

        def fail(path, body):
            if Path(path) == store.path:
                attempts.append(body.get("text"))
                return False
            return real(path, body)

        monkeypatch.setattr(turn_journal, "_supplement_write", fail)

        panel.set_input_text("/new")
        panel.send_message()
        _pump_deferred()

        assert attempts, "草稿写盘没有真的被尝试"
        assert panel.current_session_id() == first
        assert panel.attachment_paths == [doc]
        said = panel.state_text()
        assert "开了新对话" not in said, f"拒跑仍然报成功：{said!r}"
        assert "草稿" in said or "没" in said, said
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
