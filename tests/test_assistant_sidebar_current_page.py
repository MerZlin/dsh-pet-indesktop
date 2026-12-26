# -*- coding: utf-8 -*-
"""ops5.5 终审 P1 + 底部入口当前页样式（2026-11-01 追加）。

三件事都是**鼠标真点**才会暴露的：

1. 点完「新对话」之后，焦点留在那颗按钮上——用户接着敲键盘，字一个都进不了输入框；
2. 那颗按钮此时是 `:focus` 态，而 `:focus` 给的是「选中浅底」（`PRIMARY_SOFT`），与左侧
   选中会话行同色 ⇒ 一颗**动作**按钮在屏上冒充"当前选中"；
3. 底部的「设置 / 任务记录」两个入口切到各自页面后**没有当前页样式**，用户看不出自己
   在哪一页。

判据只用真实 QPA 行为（`QTest.mouseClick` / `QTest.keyClicks` / 真实抓图像素），不读
QSS 文本：这三条缺陷都能在"样式表写着对"的情况下继续存在。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402
from tests.test_assistant_standing_sidebar import (  # noqa: E402
    _near,
    _pixel_diff,
    _showing,
)
import pytest
import sys


def test_a_real_click_on_new_chat_returns_the_keyboard_to_the_input(tmp_path):
    """鼠标点「新对话」：开出来的新会话**焦点在输入框**，接着打字真的进得去。

    缺陷原状（ops5.5 终审 P1）：`clicked` 之后焦点留在那颗 `QPushButton` 上（鼠标按下时
    Qt 就把焦点给了它），`new_session()` 只重建了消息区与草稿，没有把键盘交回去——
    用户看到的是一颗亮着的按钮，敲字一个字都不出现。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        panel.activateWindow()
        app.processEvents()
        panel.set_input_text("上一句草稿")
        panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()

        button = panel.sidebar.new_session_button
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        app.processEvents()

        assert panel.current_session_id(), "新对话没有真的开出来，用例前提不成立"
        assert panel.input_text() == "", "新会话的输入区不该带着上一句的字"
        assert button.hasFocus() is False, "点完「新对话」焦点还留在按钮上"
        assert panel.input.hasFocus() is True, (
            "点完「新对话」焦点没有回到输入框：用户接着打字一个字都进不去")

        QTest.keyClicks(panel.input, "typed")
        app.processEvents()
        assert panel.input_text() == "typed", (
            f"键盘输入没有进输入框：{panel.input_text()!r}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_the_new_chat_focus_ring_does_not_borrow_the_selected_fill(tmp_path):
    """聚焦态只许**描边**，不许把「选中浅底」借过来（否则动作按钮冒充当前选中）。

    判据取两处真实像素：聚焦中的「新对话」右侧内边距一格，与左侧选中会话行的底色一格。
    两者不许同色，且按钮那格必须是主区白（描边只占边长，不占面）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        panel.activateWindow()
        app.processEvents()
        panel.set_input_text("第一条会话")
        panel.send_message()
        rid = service.sent[-1][2]
        service.finished.emit(rid, "好")
        _pump_deferred()
        panel.refresh_sessions()
        app.processEvents()
        assert panel.session_list.count() >= 1

        item = next(
            panel.session_list.item(r) for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(Qt.ItemDataRole.UserRole))
        panel.session_list.setCurrentItem(item)
        app.processEvents()
        assert item.isSelected(), "选中态是这条用例的前提"
        row = panel.session_list.visualItemRect(item)
        viewport_image = panel.session_list.viewport().grab().toImage()
        row_fill = "#%06X" % (
            viewport_image.pixel(row.left() + 6, row.center().y()) & 0xFFFFFF)
        assert _near(theme.PRIMARY_SOFT, row_fill, 12), f"选中行不是选中浅底：{row_fill}"

        button = panel.sidebar.new_session_button
        button.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        assert button.hasFocus() is True, "焦点没有落在「新对话」上，用例前提不成立"
        image = button.grab().toImage()
        focus_fill = "#%06X" % (
            image.pixel(image.width() - 6, image.height() // 2) & 0xFFFFFF)

        assert _near(theme.SURFACE, focus_fill, 12), (
            f"聚焦态把选中浅底借给了「新对话」：{focus_fill}（应当还是白底 + 描边）")
        delta = sum(
            abs(int(focus_fill[index:index + 2], 16) - int(row_fill[index:index + 2], 16))
            for index in (1, 3, 5)
        )
        assert delta >= 12, f"聚焦态的「新对话」{focus_fill} 与选中会话 {row_fill} 几乎同色"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_hover_is_not_the_selected_fill_for_actions_or_routes(tmp_path):
    """真实悬停只给中性弱底，不能借用选中行/当前页的 PRIMARY_SOFT。"""
    import time

    from PySide6.QtGui import QCursor

    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        panel.raise_()
        panel.activateWindow()
        app.processEvents()
        buttons = (
            panel.sidebar.new_session_button,
            panel.sidebar.settings_button,
            panel.sidebar.task_log_button,
        )
        for button in buttons:
            # QTest.mouseMove 在 Windows QPA 下不移动系统光标；setPos 才会产生 Enter。
            QCursor.setPos(button.mapToGlobal(button.rect().center()))
            QTest.mouseMove(button, button.rect().center())
            app.processEvents()
            deadline = time.monotonic() + 2.0
            while not button.underMouse() and time.monotonic() < deadline:
                QTest.qWait(10)
                app.processEvents()
            assert button.underMouse(), f"{button.objectName()} 没有进入真实悬停态"
            fill = _entry_fill(panel, button)
            assert not _near(theme.PRIMARY_SOFT, fill, 4), (
                f"{button.objectName()} 悬停借用了选中浅底：{fill}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def _entry_fill(panel, button) -> str:
    """入口按钮上的一格真实像素（取整个侧栏的抓图，透明底的按钮自己 grab 不解背景）。"""
    origin = button.mapTo(panel, QPoint(0, 0))
    image = panel.grab().toImage()
    return "#%06X" % (
        image.pixel(origin.x() + button.width() - 6, origin.y() + 6)
        & 0xFFFFFF)


def test_the_bottom_entry_of_the_current_page_is_the_only_one_that_is_lit(tmp_path):
    """两个导航入口按**当前页**点亮：进设置页只有设置亮，进任务记录页只有任务记录亮。

    缺陷原状（ops5.5 终审 P1 顺带）：两颗入口在任何页上长得一模一样，用户看不出自己
    现在在哪一页（而页头只有一行小字）。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _showing(panel, 940, 680)
        panel.activateWindow()
        app.processEvents()
        settings = panel.sidebar.settings_button
        tasklog = panel.sidebar.task_log_button

        plain_settings = _entry_fill(panel, settings)
        plain_tasklog = _entry_fill(panel, tasklog)
        assert not settings.property("active"), "初始（对话页）两颗入口都不该是亮的"
        assert not tasklog.property("active")
        # 普通入口与品牌栏同底；当前页入口必须换成选中浅底。
        assert _near(theme.SURFACE, plain_settings, 4), (
            f"对话页的设置入口不是侧栏底色：{plain_settings}")
        assert _near(theme.SURFACE, plain_tasklog, 4)

        QTest.mouseClick(settings, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert panel.current_page() == "settings"
        assert bool(settings.property("active")) is True, "设置页打开后设置入口没有点亮"
        assert bool(tasklog.property("active")) is False, "任务记录入口不该跟着亮"
        lit_settings = _entry_fill(panel, settings)
        assert _near(theme.PRIMARY_SOFT, lit_settings, 4), (
            f"点亮的入口不是选中浅底：{lit_settings}")
        assert _pixel_diff(
            _swatch(panel, settings), _swatch(panel, tasklog)) > 100, (
            "两格入口在设置页上长得一样：当前页没有被标出来")
        assert _entry_fill(panel, tasklog) == plain_tasklog

        QTest.mouseClick(tasklog, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert panel.current_page() == "task_log"
        assert bool(tasklog.property("active")) is True
        assert bool(settings.property("active")) is False, "换页之后旧入口还亮着"
        assert _entry_fill(panel, settings) == plain_settings
        assert _near(_entry_fill(panel, tasklog), theme.PRIMARY_SOFT, 4)

        panel.back_to_conversation()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert not settings.property("active")
        assert not tasklog.property("active")
        assert _entry_fill(panel, settings) == plain_settings
        assert _entry_fill(panel, tasklog) == plain_tasklog
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def _swatch(panel, button):
    """整块按钮的抓图（从侧栏抓图里裁出来），供逐像素比较。"""
    from PySide6.QtGui import QPixmap

    origin = button.mapTo(panel, QPoint(0, 0))
    image = panel.grab().toImage()
    return QPixmap.fromImage(
        image.copy(origin.x(), origin.y(), button.width(), button.height()))
