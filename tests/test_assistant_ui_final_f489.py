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
from tests.test_assistant_panel import _pump_deferred, _send  # noqa: E402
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
