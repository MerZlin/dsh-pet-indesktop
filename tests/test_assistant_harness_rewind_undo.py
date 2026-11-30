# -*- coding: utf-8 -*-
"""`/undo` 在**默认引擎**上的真实入口（H0-W76 缺陷 2 的行为证据）。

`tests/test_assistant_harness_rewind.py` 证的是内核三层（id 形状、改前副本、结构上不碰
client）；这一条证的是**用户按的那一下**：

1. harness 那一轮写了一个文件（这里由用例扮演"harness 已经写完"——那一步的真证据是
   `tests/test_assistant_harness_plan_mode_e2e.py` 与 Rust 侧的 `plan_mode_gate`）；
2. 产品侧那条链真的拍下了改前副本（`harness_rewind.HarnessRewind`，喂的是投影给的工具
   行形状）；
3. 默认引擎的回合**不写产品消息**，所以面板取"最近一轮"取到空串——那一条兜底必须成立，
   否则 `/undo` 连预检都过不去；
4. `/undo` 走完确认卡之后，文件真的回到改前状态，而且 **`service.sent` 还是空**：撤回
   不发模型请求（这是本族最要紧的一条，也是缺陷报告里点名的那条）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import time  # noqa: E402
from pathlib import Path  # noqa: E402

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_rewind as rewind_lane  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

HARNESS_SESSION = "session:624262977b9bcb4688aa01be"
HARNESS_TURN = "turn:60ba6db2a1f14b0e9c3d5a7b-5"


def _wait_until(predicate, budget: float = 5.0) -> bool:
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _Lane:
    """面板只会问它两件事：最近一次装了快照落点的那一轮，以及底栏的待办清单。"""

    def __init__(self, turn_id):
        self.rewind_turn = turn_id

    def plan_items(self):
        return []


def _harness_turn_wrote(tmp_path):
    """扮演 harness 的一轮：拍改前副本 → 真的把文件写出来 → 收口。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    note = workspace / "stub-note.txt"
    return workspace, note


def test_undo_restores_a_harness_write_without_asking_the_model(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        workspace, note = _harness_turn_wrote(tmp_path)
        # 面板这一刻没有用户消息（= 默认引擎的回合确实不写产品消息）。
        assert panel.last_turn_id() == ""

        session_id = panel._current_session_id()
        assert session_id, "面板必须有一个会话（快照落点按会话隔离）"
        rewind = rewind_lane.HarnessRewind(cfg, session_id, HARNESS_TURN)
        assert rewind.enabled
        assert rewind.note_rows([{
            "operation_id": "operation:o1",
            "effect_class": "write",
            "target": str(note),
        }]) == 1
        note.write_text("35 bytes written by the harness\n", encoding="utf-8")
        rewind.close()

        # 面板的"哪一轮"兜底：卡上没有、消息里没有，取 harness 侧那一轮。
        panel._harness_lane = _Lane(HARNESS_TURN)
        assert panel._undo_target_turn() == HARNESS_TURN
        # 真预检必须放行（空串 = 继续走确认卡）：这就是"默认引擎上 /undo 能不能用"的
        # 判据——修前它必然回「还没有可以撤回的一轮」。
        assert panel.rewind_precheck(panel._undo_target_turn()) == ""

        sent_before = len(service.sent)
        said = panel.undo_turn()
        assert said.startswith("正在撤回"), said
        assert _wait_until(lambda: not note.exists()), (
            "/undo 之后文件必须回到改前状态（原先是新增）")
        # 撤回不发模型请求：一次都没有多出来。
        assert len(service.sent) == sent_before == 0
        assert "撤回" in panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_confirmation_card_comes_before_any_restore(tmp_path):
    """`/undo` 仍然走那张确认卡：不确认就一个字节都不动。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        workspace, note = _harness_turn_wrote(tmp_path)
        rewind = rewind_lane.HarnessRewind(cfg, panel._current_session_id(), HARNESS_TURN)
        rewind.note_rows([{"operation_id": "operation:o1", "effect_class": "write",
                           "target": str(note)}])
        note.write_text("clobbered\n", encoding="utf-8")
        rewind.close()
        panel._harness_lane = _Lane(HARNESS_TURN)

        panel.set_input_text("/undo")
        panel.send_message()
        _pump_deferred()
        assert _wait_until(lambda: panel.pending_confirmation_dialog() is not None), (
            "确认卡没出现：用户会在没点头的情况下被改文件")
        # 卡还在，文件一个字都没动。
        assert note.read_text(encoding="utf-8") == "clobbered\n"

        dialog = panel.pending_confirmation_dialog()
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        assert _wait_until(lambda: not note.exists())
        assert len(service.sent) == 0
    finally:
        panel.deleteLater()
        _pump_deferred()
