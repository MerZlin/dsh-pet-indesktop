# -*- coding: utf-8 -*-
"""Astra UI 终审 F4 / F8 / F9：联合布局、worker 忙闲契约、停止图标静息中性。

全部走真实 Qt 面板与事件循环；不启动真实 provider。
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLineEdit, QScrollArea  # noqa: E402

from pet.assistant import chrome, theme  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant.decision_dock import MIN_MESSAGE_AREA  # noqa: E402
from pet.assistant.harness_lane import HarnessLane  # noqa: E402
from pet.chat import lifecycle as lifecycle_mod  # noqa: E402
from tests.test_assistant_overhaul_p import mount_goal  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _send  # noqa: E402
from tests.test_assistant_self_drawn_theme import (  # noqa: E402
    DARK,
    _close_colour,
    _icon_ink,
    _wait_until,
    _write_theme_atomically,
)

app = QApplication.instance() or QApplication([])

TARGET = "D:/workspace/项目/card-allow.txt"


def _approval_view():
    request = SimpleNamespace(
        request_id="request:f4",
        summary=f"fs.write: fs.write on {TARGET}",
        options=("allow", "deny"),
        child_task="",
        raw={
            "toolName": "fs.write",
            "normalizedTarget": TARGET,
            "summary": f"fs.write: fs.write on {TARGET}",
            "changeSummary": "项目笔记：补充三条待办",
        },
    )
    return SimpleNamespace(pending_approvals=(request,))


def _busy_joint(panel, service, tmp_path):
    """真实忙态 + 待验收目标 + 批准审批 + 一份附件同时在场。"""
    rid = _send(panel, service, "整理项目")
    assert panel._busy and panel.stop_button.isVisibleTo(panel)
    goal = mount_goal(panel)
    lane = HarnessLane(panel)
    lane.assistant = lambda: None
    lane._sync_approval_card(_approval_view())
    _pump_deferred()
    card = lane._approval_card
    doc = tmp_path / "说明.txt"
    doc.write_text("资料", encoding="utf-8")
    assert panel.attachments.add_attachments([doc]) == [doc]
    _pump_deferred()
    return rid, lane, goal, card


def _inside_viewport(widget, viewport) -> bool:
    rect = widget.rect().translated(widget.mapTo(viewport, QPoint(0, 0)))
    return viewport.rect().contains(rect)


def _assert_decision_essentials_visible(panel, approval):
    _assert_decision_essentials_scrollable(panel, approval)


def _assert_decision_essentials_scrollable(panel, approval):
    """审批卡保留自然高度并用内部滚动：按钮初始完整可见，每段文本可滚到完整可见。

    860×580 同时有 goal/活动坞 26、状态行 15、附件 46、12 行草稿 160、消息区 160
    时，底栏留给决策坞的视口只有约 45px；审批卡「问句 → 动作」的自然跨度是
    111px（卡本身 159px），两者不可能同屏。这里不压卡、不裁字，只要求内部滚动
    让每一段文本各自完整落入视口，动作按钮在初始焦点下完整可见。
    """
    scroll = panel.decision_dock.scroll_area()
    viewport = scroll.viewport()
    assert approval.height() >= approval.minimumSizeHint().height(), (
        "卡片被压扁", approval.height(), approval.minimumSizeHint().height())
    assert viewport.height() > 0
    for button in (approval.deny_button, approval.allow_button):
        assert button.isVisible()
        assert _inside_viewport(button, viewport), "动作按钮不在决策视口内"
    bar = scroll.verticalScrollBar()
    if approval.height() > viewport.height():
        assert bar.maximum() > 0, "卡片高于视口却没有内部滚动"
    content = scroll.widget()
    focused = QApplication.focusWidget()
    if focused is not None:
        focused.clearFocus()
    try:
        for widget in (approval.question_label, approval._diff_display, approval.info_label):
            assert widget.isVisible() and widget.height() <= viewport.height(), (
                widget.objectName(), widget.height(), viewport.height())
            bar.setValue(widget.mapTo(content, QPoint(0, 0)).y())
            app.processEvents()
            assert _inside_viewport(widget, viewport), (
                widget.objectName(), widget.mapTo(viewport, QPoint(0, 0)).y(),
                widget.height(), viewport.height())
    finally:
        if focused is not None and focused.isVisible():
            focused.setFocus(Qt.FocusReason.TabFocusReason)
            app.processEvents()
    rect = panel.decision_dock.rect().translated(
        panel.decision_dock.mapTo(panel, QPoint(0, 0)))
    composer = panel.composer.rect().translated(panel.composer.mapTo(panel, QPoint(0, 0)))
    assert rect.bottom() <= composer.top(), (rect.getRect(), composer.getRect())


def _assert_no_vertical_overlap(panel):
    bottom = panel.composer.parentWidget()
    items = []
    for index in range(bottom.layout().count()):
        widget = bottom.layout().itemAt(index).widget()
        if widget is not None and widget.isVisibleTo(panel) and widget.height() > 0:
            items.append((widget.objectName(), widget.geometry()))
    items.sort(key=lambda item: item[1].top())
    for (name_a, rect_a), (name_b, rect_b) in zip(items, items[1:]):
        assert rect_a.bottom() < rect_b.top(), (name_a, rect_a.getRect(), name_b, rect_b.getRect())


@pytest.mark.parametrize("size", [(860, 580), (940, 680)])
def test_f4_joint_busy_compresses_activity_before_decision(tmp_path, size):
    panel, service, _cfg = _panel(tmp_path)
    panel.resize(*size)
    panel.show()
    panel.activateWindow()
    _pump_deferred()
    rid = lane = None
    try:
        rid, lane, goal, approval = _busy_joint(panel, service, tmp_path)
        assert (panel.width(), panel.height()) == size
        assert panel._busy and panel.stop_button.isVisibleTo(panel)
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        assert panel.decision_dock.isVisibleTo(panel)

        assert approval.deny_button.hasFocus()
        _assert_decision_essentials_visible(panel, approval)
        _assert_no_vertical_overlap(panel)

        activity = panel.activity_dock
        natural = activity.natural_height()
        assert activity.height() <= natural
        if activity.height() < natural:
            assert activity.compressed()
            goal_scroll = goal.findChild(QScrollArea)
            assert goal_scroll is not None
            assert goal_scroll.height() > 0
            assert goal_scroll.verticalScrollBar().maximum() > 0

        scroll = panel.decision_dock.scroll_area()
        if scroll.viewport().height() < approval.height():
            assert scroll.verticalScrollBar().maximum() > 0

        goal_note = goal.findChild(QLineEdit)
        assert goal_note is not None
        goal_note.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        goal_scroll = goal.findChild(QScrollArea)
        assert goal_scroll.viewport().rect().contains(
            goal_note.mapTo(goal_scroll.viewport(), goal_note.rect().center()))
    finally:
        if rid is not None:
            service.finished.emit(rid, "完成")
            _pump_deferred()
        if lane is not None:
            lane._drop_approval_card()
            _pump_deferred()
        panel.setProperty("petAppExit", True)
        panel.close()
        _pump_deferred()


@pytest.mark.parametrize("multiline", [False, True])
def test_f4_narrow_first_mount_keeps_question_and_essentials_visible(tmp_path, multiline):
    panel, service, _cfg = _panel(tmp_path)
    panel.resize(860, 580)
    panel.show()
    panel.activateWindow()
    _pump_deferred()
    rid = lane = None
    try:
        rid, lane, _goal, approval = _busy_joint(panel, service, tmp_path)
        if multiline:
            panel.set_input_text("待核对的材料\n" * 12)
        _pump_deferred()
        if multiline:
            _assert_decision_essentials_scrollable(panel, approval)
        else:
            _assert_decision_essentials_visible(panel, approval)
        assert approval.deny_button.hasFocus()
        assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
        _assert_no_vertical_overlap(panel)
    finally:
        if rid is not None:
            service.finished.emit(rid, "完成")
            _pump_deferred()
        if lane is not None:
            lane._drop_approval_card()
            _pump_deferred()
        panel.setProperty("petAppExit", True)
        panel.close()
        _pump_deferred()


def test_f4_continuous_resize_keeps_constraints(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    panel.resize(1440, 900)
    panel.show()
    panel.activateWindow()
    _pump_deferred()
    rid = lane = None
    try:
        rid, lane, goal, approval = _busy_joint(panel, service, tmp_path)
        for size in ((1440, 900), (940, 680), (860, 580), (1100, 700),
                     (860, 580), (940, 680), (1440, 900)):
            panel.resize(*size)
            _pump_deferred()
            assert panel.size().toTuple() == size
            assert panel._busy and panel.stop_button.isVisibleTo(panel)
            assert panel.conversation_stack.height() >= MIN_MESSAGE_AREA
            _assert_decision_essentials_visible(panel, approval)
            _assert_no_vertical_overlap(panel)
            scroll = panel.decision_dock.scroll_area()
            if scroll.viewport().height() < approval.height():
                assert scroll.verticalScrollBar().maximum() > 0
            activity = panel.activity_dock
            if activity.height() < activity.natural_height():
                assert activity.compressed()
                goal_scroll = goal.findChild(QScrollArea)
                assert goal_scroll is not None and goal_scroll.height() > 0
    finally:
        if rid is not None:
            service.finished.emit(rid, "完成")
            _pump_deferred()
        if lane is not None:
            lane._drop_approval_card()
            _pump_deferred()
        panel.setProperty("petAppExit", True)
        panel.close()
        _pump_deferred()


# ================================================================== F8
def test_f8_worker_only_busy_counts_as_live_work(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        assert panel._service is service
        assert not panel._busy and not panel._steering_pending and not panel._delivery_barriers
        assert panel._prepare_job is None and getattr(panel, "_harness_lane", None) is None
        calls = []
        original = service.has_running_workers

        def probe():
            calls.append(True)
            return original()

        service.has_running_workers = probe
        service.worker.running = True
        assert panel.has_live_work() is True, "只有 worker 存活也必须算有活儿"
        assert calls, "worker 探针没有被调用"
        assert calls.count(True) >= 1
        service.worker.running = False
        assert panel.has_live_work() is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_f8_worker_busy_contract_shared_with_lifecycle():
    assert lifecycle_mod.has_running_workers(SimpleNamespace(has_running_workers=lambda: True))
    assert not lifecycle_mod.has_running_workers(SimpleNamespace(has_running_workers=lambda: False))

    class _Raises:
        def has_running_workers(self):
            raise RuntimeError("deleted")

    assert lifecycle_mod.has_running_workers(_Raises()) is False
    assert lifecycle_mod.has_running_workers(SimpleNamespace(busy=True))
    assert lifecycle_mod.has_running_workers(SimpleNamespace(busy=lambda: True))
    assert not lifecycle_mod.has_running_workers(SimpleNamespace(busy=lambda: False))


def test_f8_release_rechecks_workers_after_connecting_finished():
    from PySide6.QtWidgets import QWidget
    from tests.test_assistant_panel import _FakeWorker

    class _SequenceService:
        def __init__(self):
            self.worker = _FakeWorker()
            self.worker.running = True
            self._workers = [self.worker]
            self.calls = 0

        def has_running_workers(self):
            self.calls += 1
            # 第一次忙碌，连上 finished 之后立刻退出：第二次复查必须发现它已退出。
            return self.calls == 1

    window = QWidget()
    service = _SequenceService()
    lifecycle_mod.release_window_when_idle(window, service)
    assert service.calls == 2, "建立 finished 连接之后要再复查一次 worker"
    assert window._release_committed is True
    _pump_deferred()


def test_f8_visible_close_asks_and_release_rechecks_worker(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    _pump_deferred()
    try:
        service.worker.running = True
        calls = []
        original = service.has_running_workers

        def probe():
            calls.append(True)
            return original()

        service.has_running_workers = probe
        panel.close()
        _pump_deferred()
        assert panel.isVisible() and panel.close_confirm.is_open()
        assert service.stopped_calls == 0
        assert not panel._release_committed
        panel.close_confirm.cancel_button.click()
        _pump_deferred()
        assert panel.isVisible() and not panel._release_committed

        before = len(calls)
        panel.close()
        _pump_deferred()
        assert panel.close_confirm.is_open()
        panel.close_confirm.confirm_button.click()
        _pump_deferred()
        assert service.stopped_calls >= 1
        # 关闭确认之后仍要先复查 worker：线程没退就不许销毁。
        assert len(calls) - before >= 2, "关闭路径没有二次复查 worker"
        assert not service.detached
        assert not panel._release_committed
        service.worker.running = False
        service.worker.finished.emit()
        _pump_deferred()
        assert not shiboken6.isValid(panel), "worker 退出并二次复查后才允许销毁"
        assert service.detached
    finally:
        service.worker.running = False
        if shiboken6.isValid(panel):
            if panel.isVisible():
                panel.setProperty("petAppExit", True)
                panel.close()
            panel.deleteLater()
        _pump_deferred()


# ================================================================== F9
def test_f9_panel_stop_icon_is_neutral_and_hot_theme_synced(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    panel.resize(940, 680)
    panel.show()
    _pump_deferred()
    try:
        expected_rest = chrome.stop_icon_ink(config=cfg)
        ink = _icon_ink(panel.stop_button.icon(), 16)
        assert _close_colour(ink, expected_rest), (ink, expected_rest)
        assert _close_colour(ink, theme.INK_MUTED.upper()), (ink, theme.INK_MUTED)
        assert not _close_colour(ink, theme.FAIL.upper()), "静息停止图标不许用失败色"
        assert theme.contrast_ratio(ink, theme.SURFACE) >= 4.5

        failed = chrome.stop_icon_ink(config=cfg, failed=True)
        assert _close_colour(failed, theme.FAIL.upper()), (failed, theme.FAIL)
        assert not _close_colour(failed, ink)

        theme_path = theme.user_theme_path(cfg)
        _write_theme_atomically(theme_path, DARK)
        expected_dark = lambda: chrome.stop_icon_ink(config=cfg)  # noqa: E731
        assert _wait_until(lambda: panel.styleSheet() == theme.stylesheet(cfg)
                           and _close_colour(_icon_ink(panel.stop_button.icon(), 16),
                                             expected_dark()))
        dark_ink = _icon_ink(panel.stop_button.icon(), 16)
        assert _close_colour(dark_ink, DARK["INK_MUTED"]), dark_ink
        assert not _close_colour(dark_ink, DARK["FAIL_TEXT"]), "暗色静息停止图标仍是危险色"
        assert theme.contrast_ratio(dark_ink, DARK["SURFACE"]) >= 4.5

        _write_theme_atomically(theme_path, "{}")
        assert _wait_until(lambda: panel.styleSheet() == theme.stylesheet(cfg)
                           and _close_colour(_icon_ink(panel.stop_button.icon(), 16),
                                             theme.INK_MUTED.upper()))
        assert _close_colour(_icon_ink(panel.stop_button.icon(), 16),
                             theme.INK_MUTED.upper())
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
