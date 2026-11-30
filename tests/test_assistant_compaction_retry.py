# -*- coding: utf-8 -*-
"""自动压缩熔断后的**真实重试入口**（P2 #10）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` #10）：连续失败把自动压缩掐掉之后，
屏上只说"不会再自动重试"，用户只能新开会话或重启。要求：给一枚「再试一次」，
走既有 compaction 的**重置熔断**，不重启、不新开会话；只有用户重试或真实新事实才重置，
**不自动无限循环**；状态文案说清失败与可继续的动作。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import problem_notice  # noqa: E402
from pet.chat import compaction  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


@pytest.fixture()
def session_id():
    sid = "sess:compaction-retry"
    compaction._states.pop(sid, None)
    yield sid
    compaction._states.pop(sid, None)


def _break_it(sid: str, times: int = compaction.FAILURE_STREAK_LIMIT) -> None:
    """把这条会话真的连续失败 `times` 次。

    走的是 `compaction._run_safely` 失败分支的**同一条记账入口**（`_remember_state_locked`
    + 自增 streak），不自己编一个"算作失败"的旁路。
    """
    streak = 0
    for _ in range(times):
        streak += 1
        compaction._remember_state_locked(
            sid, "failed", "RuntimeError: boom", outcome="failed", failure_streak=streak)


def test_the_breaker_really_blocks_until_it_is_reset(session_id):
    _break_it(session_id)
    guard = compaction.compaction_guard(session_id)
    assert guard.blocked is True, guard
    assert guard.reason == compaction.GUARD_FAILURE_STREAK, guard

    assert compaction.reset_guard(session_id) is True
    guard = compaction.compaction_guard(session_id)
    assert guard.blocked is False, guard
    assert compaction.compaction_state(session_id).failure_streak == 0


def test_reset_is_not_a_free_loop(session_id):
    """重试之后如果再连续失败，熔断会**再次**立起来（不是永久放行、也不是自动重试）。"""
    _break_it(session_id)
    compaction.reset_guard(session_id)
    _break_it(session_id)
    assert compaction.compaction_guard(session_id).blocked is True


def test_reset_guard_keeps_the_rest_of_the_state(session_id):
    """只清熔断计数与 refill 闸，不碰摘要/覆盖范围（那才是用户已接受的历史）。"""
    _break_it(session_id)
    compaction._remember_state_locked(session_id, "failed", "boom")
    before = compaction.compaction_state(session_id)
    compaction.reset_guard(session_id)
    after = compaction.compaction_state(session_id)
    assert after.state == before.state
    assert after.failure == before.failure
    assert after.failure_streak == 0


def test_the_panel_offers_a_real_retry_and_the_click_resets_the_breaker(tmp_path, session_id):
    """真面板：暂停态挂出问题行 + 「再试一次」；点下去真的重置熔断并说清下一步。"""
    from tests.test_assistant_settings_visual_spec import _open_settings_panel

    _break_it(session_id)
    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        panel._compaction_session = session_id
        panel.refresh_compaction(session_id)
        _pump()

        assert problem_notice.PROBLEM_COMPACTION in panel._problems, panel._problems
        text, _detail = panel._problems[problem_notice.PROBLEM_COMPACTION]
        assert "暂停" in text, text
        action = panel._problem_action(problem_notice.PROBLEM_COMPACTION)
        assert action is not None, "暂停态没有可继续的动作"
        label, callback = action
        assert label == "再试一次", label
        assert not panel._notice_action.isHidden(), "按钮没摆出来"

        callback()
        _pump()
        assert problem_notice.PROBLEM_COMPACTION not in panel._problems
        assert compaction.compaction_guard(session_id).blocked is False
        assert "下一轮" in panel.state_label.text() or "恢复" in panel.state_label.text(), (
            panel.state_label.text())
    finally:
        panel.close()
        panel.deleteLater()


def test_a_non_paused_session_shows_no_retry(tmp_path, session_id):
    from tests.test_assistant_settings_visual_spec import _open_settings_panel

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        panel._compaction_session = session_id
        panel.refresh_compaction(session_id)
        _pump()
        assert problem_notice.PROBLEM_COMPACTION not in panel._problems
    finally:
        panel.close()
        panel.deleteLater()


def test_the_paused_copy_says_what_failed_and_what_can_be_done():
    """状态行/问题行的文案：失败次数 + 可继续动作，不再只有"不会再自动重试"。"""
    from pet.assistant import compaction_retry

    state = compaction.CompactionState(state="failed", outcome="failed",
                                       failure="RuntimeError: boom",
                                       failure_streak=compaction.FAILURE_STREAK_LIMIT)
    text, tooltip, _kind = compaction_retry.display(state)
    assert "暂停" in text
    assert "再试一次" in tooltip or "再试一次" in text, tooltip
    assert "不会再自动重试" not in tooltip, tooltip
