# -*- coding: utf-8 -*-
"""Rust 执行侧撤销在助手页内的完整用户路径。

真面板、真 stdio Harness、脚本 provider；不联网。覆盖 GUI 阻塞时 pre 仍是原版、
新增文件撤销删除、外部修改冲突、恢复审批拒绝与审批中停止。受理回执不算恢复成功。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import turn_rewind as legacy_rewind  # noqa: E402
from pet.chat.exec_runtime import peek_exec_runtime, reset_exec_runtime  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

app = QApplication.instance() or QApplication([])

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness binary is unavailable")

ORIGINAL = b"original A\n"
TOOL_WRITE = b"tool B\n"
EXTERNAL = b"external C\n"


@pytest.fixture(autouse=True)
def _clean_exec_runtime():
    """每例使用自己的执行工作区；同一例内重开面板仍复用真执行器。"""
    reset_exec_runtime()
    yield
    reset_exec_runtime()


def _pump(predicate, budget=30.0):
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


def _make_panel(tmp_path, target, *, approval):
    script = write_script(tmp_path, [
        {"toolCalls": [{"name": "fs.write", "arguments": {
            "path": str(target).replace("\\", "/"), "content": TOOL_WRITE.decode(),
        }}], "finishReason": "tool_use"},
        {"text": "写完了。", "finishReason": "stop"},
    ])
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", approval)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(target.parent))
    config.set("assistant_harness_verify", "off")
    assert config.save() is True
    return asst_panel.AssistantPanel(config, service=_FakeService())


def _run_source_turn(panel, target, *, approval):
    panel.set_input_text("把那条记录改写一下")
    panel.send_message()
    runtime = peek_exec_runtime()
    assert runtime is not None
    assert Path(runtime.workspace_root) == target.parent, runtime.workspace_root
    lane = lane_mod.lane_for(panel)
    assert lane is not None and lane.turn is not None
    turn_id = lane.rewind_turn
    assert turn_id
    client, identity = lane.turn.client, lane.turn.identity
    if approval == "ask":
        assert _pump(lambda: lane._approval_card is not None), panel.state_text()
        lane._approval_card.allow_button.click()
    assert _pump(lambda: not panel._busy), panel.state_text()
    assert target.read_bytes() == TOOL_WRITE
    read = client.read_rewind(identity, turn_id)
    assert len(read["entries"]) == 1
    # 新回合的唯一撤销 owner 是 Rust；不得再双写旧 Python 快照库。
    assert not legacy_rewind.list_changes(panel.config, panel._current_session_id(), turn_id)
    return lane, turn_id, read


def _start_undo(panel):
    panel.set_input_text("/undo")
    panel.send_message()
    assert _pump(lambda: panel.pending_confirmation_dialog() is not None, 10), panel.state_text()
    dialog = panel.pending_confirmation_dialog()
    QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
    assert _pump(lambda: panel.pending_confirmation_dialog() is None, 10), panel.state_text()


def _close(panel):
    try:
        lane_mod.close_lane(panel)
    finally:
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("case", ["overwrite", "created", "conflict"])
def test_undo_uses_execution_versions_and_preserves_external_edits(tmp_path, case):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        if case != "created":
            target.write_bytes(ORIGINAL)
        panel = _make_panel(tmp_path, target, approval="allow")
        try:
            lane, turn_id, read = _run_source_turn(panel, target, approval="allow")
            before = read["entries"][0]["before"]
            if case == "created":
                assert before is None
            else:
                assert before["totalBytes"] == len(ORIGINAL)
            if case == "conflict":
                target.write_bytes(EXTERNAL)

            _start_undo(panel)
            assert _pump(lambda: panel._undo_job is None, 20), panel.state_text()
            if case == "conflict":
                assert target.read_bytes() == EXTERNAL
                assert "没撤回" in panel.state_text(), panel.state_text()
            elif case == "created":
                assert not target.exists()
                assert "撤回了 1 处" in panel.state_text(), panel.state_text()
            else:
                assert target.read_bytes() == ORIGINAL
                assert "撤回了 1 处" in panel.state_text(), panel.state_text()
        finally:
            _close(panel)


def test_a_restore_denial_leaves_the_tool_version_and_says_so(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        target.write_bytes(ORIGINAL)
        panel = _make_panel(tmp_path, target, approval="ask")
        try:
            lane, _turn_id, _read = _run_source_turn(panel, target, approval="ask")
            _start_undo(panel)
            assert _pump(lambda: lane._approval_card is not None, 15), panel.state_text()
            lane._approval_card.deny_button.click()
            assert lane._approval_card.deny_button.text() == "确认不允许"
            lane._approval_card.deny_button.click()
            assert _pump(lambda: panel._undo_job is None, 20), panel.state_text()
            assert target.read_bytes() == TOOL_WRITE
            assert "没撤回" in panel.state_text(), panel.state_text()
        finally:
            _close(panel)


def test_the_page_stop_cancels_a_restore_waiting_for_approval(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        target.write_bytes(ORIGINAL)
        panel = _make_panel(tmp_path, target, approval="ask")
        try:
            lane, _turn_id, _read = _run_source_turn(panel, target, approval="ask")
            _start_undo(panel)
            assert _pump(lambda: lane._approval_card is not None, 15), panel.state_text()
            assert panel._undo_job is not None
            panel.show()
            app.processEvents()
            assert panel.stop_button.isVisible(), "撤销等待审批时用户也必须能停止"
            panel.stop_button.click()
            assert _pump(lambda: panel._undo_job is None, 20), panel.state_text()
            assert target.read_bytes() == TOOL_WRITE
            assert "撤回已取消" in panel.state_text(), panel.state_text()
        finally:
            _close(panel)


def test_reopening_the_harness_session_restores_the_same_historical_turn(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        target.write_bytes(ORIGINAL)
        panel = _make_panel(tmp_path, target, approval="allow")
        config = panel.config
        try:
            lane, turn_id, _read = _run_source_turn(panel, target, approval="allow")
            harness_session = lane.harness_session_id()
        finally:
            _close(panel)

        reopened = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane = lane_mod.lane_for(reopened)
            assert lane is not None
            assert lane.open_session(harness_session) is True, reopened.state_text()
            assert lane.latest_rewind_turn() == turn_id, "重开后必须能定位原来的 Harness 回合"
            _start_undo(reopened)
            assert _pump(lambda: reopened._undo_job is None, 20), reopened.state_text()
            assert target.read_bytes() == ORIGINAL
            assert "撤回了 1 处" in reopened.state_text(), reopened.state_text()
        finally:
            _close(reopened)
