# -*- coding: utf-8 -*-
"""附项 A（1/2/4/5）：把"让用户自己去找"的四条收成产品内的真实入口。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` 附项 A）：
① 定时任务不该让普通用户去右键菜单里找；② 额外可读目录不该"只在配置文件里设置"；
④ 换引擎不该只甩一句"重启才生效"；⑤ 核对/故障时不给"看这一轮记录"的入口。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])



def _pump(n: int = 6) -> None:
    for _ in range(n):
        app.processEvents()


# ---------------------------------------------------------------- ① 定时任务入口
def test_the_exec_page_has_a_real_scheduler_entry(tmp_path):
    from pet.assistant.execution_page import ExecutionPage

    opened: list[int] = []
    page = ExecutionPage(Config(base=tmp_path / "cfg"),
                         on_open_scheduler=lambda: opened.append(1))
    try:
        buttons = [b for b in page.findChildren(QPushButton)
                   if b.objectName() == "assistantOpenScheduler"]
        assert buttons, "对话偏好页没有定时任务入口"
        button = buttons[0]
        assert button.text() == settings_copy.EXEC_SCHEDULER_OPEN
        button.click()
        assert opened == [1], "按钮没有真的打开调度设置"
        # 文案不再把用户送去右键菜单
        said = settings_copy.EXEC_SCHEDULER_DESC
        assert "右键菜单" not in said, said
    finally:
        page.deleteLater()


def test_without_a_host_the_scheduler_button_says_why_it_cannot(tmp_path):
    from pet.assistant.execution_page import ExecutionPage

    page = ExecutionPage(Config(base=tmp_path / "cfg"))
    try:
        button = next(b for b in page.findChildren(QPushButton)
                      if b.objectName() == "assistantOpenScheduler")
        assert button.isEnabled() is False, "拿不到入口时装成能按"
        assert "这个窗口" in button.toolTip() or "接不上" in button.toolTip(), button.toolTip()
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- ② 额外可读目录
def test_extra_read_dirs_can_be_added_and_removed_in_page(tmp_path):
    from pet.assistant.extra_read_dirs import ExtraReadDirsEditor, read_roots, write_roots

    config = Config(base=tmp_path / "cfg")
    write_roots(config, [str(tmp_path / "one")])
    assert read_roots(config) == [str(tmp_path / "one")]

    editor = ExtraReadDirsEditor(config)
    try:
        editor.add_root(str(tmp_path / "two"))
        _pump()
        assert read_roots(config) == [str(tmp_path / "one"), str(tmp_path / "two")]
        editor.remove_root(str(tmp_path / "one"))
        _pump()
        assert read_roots(config) == [str(tmp_path / "two")]
        # 单一 writer：仍然写的是同一个既有键（不新开第二份配置）
        assert "two" in str(config.get("chat_agent_fs_roots", ""))
    finally:
        editor.deleteLater()


def test_the_extra_dirs_copy_no_longer_says_config_file_only():
    assert "配置文件" not in settings_copy.ADVANCED_DIAG_EXTRA_DIRS
    assert "文件夹" in settings_copy.ADVANCED_DIAG_EXTRA_DIRS or "目录" in settings_copy.ADVANCED_DIAG_EXTRA_DIRS


# ---------------------------------------------------------------- ④ 引擎热应用
def test_a_pending_engine_change_can_be_applied_without_losing_drafts(tmp_path):
    from pet.assistant.harness_session import ENGINE_DEFAULT, ENGINE_OFF
    from pet.assistant.settings import AssistantSettingsDrawer  # noqa: F401  (import 面)

    from pet.assistant import harness_lane as lane_mod

    class Assistant:
        engine = ENGINE_DEFAULT

        def __init__(self):
            self.closed = 0

        def close(self):
            self.closed += 1

    class Lane(lane_mod.HarnessLane):
        def __init__(self, panel):
            super().__init__(panel)
            self._assistant = Assistant()
            self.fake = self._assistant

    class Panel:
        def __init__(self, config):
            self.config = config
            self._busy = False
            self.states: list[str] = []

        def _set_state(self, text, **_kw):
            self.states.append(text)

        def _current_session_id(self):
            return "session:x"

    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", ENGINE_OFF)
    panel = Panel(config)
    lane = Lane(panel)
    assert lane.engine_needs_restart() is True
    assert lane.apply_engine_now() is True
    assert lane.fake.closed == 1, "旧接线没有被收口"
    assert lane.engine_needs_restart() is False, "应用之后仍然说需要重启"
    assert any("下一" in state or "已" in state for state in panel.states), panel.states


def test_applying_is_refused_while_a_turn_is_running(tmp_path):
    from pet.assistant import harness_lane as lane_mod
    from pet.assistant.harness_session import ENGINE_DEFAULT, ENGINE_OFF

    class Lane(lane_mod.HarnessLane):
        def __init__(self, panel):
            self.panel = panel
            self._closed = False
            self._assistant = type("A", (), {"engine": ENGINE_DEFAULT, "close": lambda self: None})()

    class Panel:
        def __init__(self, config):
            self.config = config
            self._busy = True
            self.states = []

        def _set_state(self, text, **_kw):
            self.states.append(text)

        def _current_session_id(self):
            return "session:x"

    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", ENGINE_OFF)
    panel = Panel(config)
    lane = Lane(panel)
    assert lane.apply_engine_now() is False, "跑着的时候不该换引擎"
    assert any("跑完" in state or "这一轮" in state for state in panel.states), panel.states


# ---------------------------------------------------------------- ⑤ 看这一轮记录
def test_the_reconcile_card_offers_the_task_log_for_this_turn():
    from pet.assistant.reconcile_card import OPEN_LOG_TEXT, ReconcileCard

    opened: list[int] = []
    card = ReconcileCard(
        None, pending=[{"toolName": "fs.write", "target": "a.md", "operationId": "op-1"}],
        on_reconcile=lambda *_a, **_k: None, on_dismiss=lambda: None,
        on_open_log=lambda: opened.append(1))
    try:
        assert card.open_log_button.isVisibleTo(card) is True
        assert card.open_log_button.text() == OPEN_LOG_TEXT
        card.open_log_button.click()
        assert opened == [1]
        # 只跳记录：不许顺手把核对"记录"掉
        assert card._pending, "看记录不该改变待核对的事实"
    finally:
        card.deleteLater()


def test_the_fault_problem_row_can_jump_to_the_log(tmp_path):
    """故障（结果尚未确认）那条问题行也带同一入口，语义仍是"看证据 + 人工核对"。"""
    from pet.assistant import harness_lane as lane_mod
    from pet.assistant import problem_notice

    opened: list[str] = []
    calls: list[tuple] = []

    class Panel:
        config = Config(base=tmp_path / "cfg")
        _busy = False

        def __init__(self):
            self.settings_host = None
            self.pending_plan_start = "session:annex-a:1"

        def open_task_log_for_session(self, session_id=""):
            opened.append(session_id)
            return True

        def hold_queue(self) -> None:
            calls.append(("hold_queue",))

        def _drop_pending_plan_start(self, *, fault: bool = False) -> bool:
            calls.append(("_drop_pending_plan_start", fault))
            had_pending = self.pending_plan_start is not None
            self.pending_plan_start = None
            return had_pending

        def _set_state(self, *_a, **_k):
            pass

        def _set_problem(self, key, text, **kwargs):
            self.problem = (key, text, kwargs)

        def _clear_problem(self, *_a, **_k):
            pass

        def _set_busy(self, busy, *_a, **_k):
            calls.append(("_set_busy", busy))

        def _mark_turn_job_unconfirmed(self, *_a, **_k):
            pass

        def _show_need_confirm(self, *_a, **_k):
            pass

        def _scroll_to_bottom(self, **_k):
            pass

    panel = Panel()
    lane = lane_mod.HarnessLane(panel)
    lane.session_id = "session:annex-a"
    from pet.assistant import harness_session as session_mod

    fault = session_mod.TurnFault(session_mod.FAULT_TRANSPORT, RuntimeError("boom"))
    try:
        lane.on_fault(fault)
        key, text, kwargs = panel.problem
        assert key == problem_notice.PROBLEM_FAULT
        assert "看这一轮记录" in str(kwargs.get("detail")), kwargs
        label, callback = kwargs["action"]
        assert label == "看这一轮记录"
        assert "重新连接" in str(kwargs.get("detail")), "重连入口不许被替换掉"
        callback()
        assert opened == ["session:annex-a"], opened
        assert ("hold_queue",) in calls, calls
        assert ("_drop_pending_plan_start", True) in calls, calls
        assert panel.pending_plan_start is None, "故障后待派发的批准计划必须撤掉"
        assert calls.index(("hold_queue",)) < calls.index(("_set_busy", False)), calls
        assert calls.index(("_drop_pending_plan_start", True)) < calls.index(("_set_busy", False)), calls
    finally:
        lane_mod.close_lane(panel)
