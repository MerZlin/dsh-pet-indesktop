# -*- coding: utf-8 -*-
"""`pet/assistant/reveal.py` 的定向守卫：定位要跟着**结算信号**重算。

`tests/test_assistant_journey_45.py` 端到端跑的是真面板，但它靠"这次会话刚好结算了
两步"来触发缺陷；一旦面板将来只排一次版，那两条用例会继续绿而机制却可能已经退化。
这里用真 `QScrollArea` 直接点名机制本身：

1. 定位落在第一步布局上之后，内容再变一次（上方格子变矮），目标必须被**重新**滚进视野；
2. 静默超过 `SETTLE_MS` 之后布局又变，**不能**再把用户的滚动拽回去（那次定位已经结束）；
3. 目标格被销毁（会话重载/清空）时不许抛，只能安静放弃；
4. 没有气泡/越界序号不抛，且越界夹到最末一格。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pet.assistant import reveal as reveal_mod  # noqa: E402

app = QApplication.instance() or QApplication([])

ROWS = 40
ROW_HEIGHT = 120
VIEWPORT_HEIGHT = 300
TARGET = 5


def _pump(ms: int = 60) -> None:
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _scroll_area() -> tuple[QScrollArea, list[QWidget]]:
    """一个 40 行、每行 120px 的滚动区：内容远高于视口，定位才有证伪力。"""
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.setSpacing(0)
    rows = []
    for _ in range(ROWS):
        row = QWidget()
        row.setFixedHeight(ROW_HEIGHT)
        layout.addWidget(row)
        rows.append(row)
    layout.addStretch(1)
    scroll.setWidget(body)
    scroll.resize(400, VIEWPORT_HEIGHT)
    scroll.show()
    return scroll, rows


def _offset(scroll: QScrollArea, widget: QWidget) -> QPoint:
    return widget.mapTo(scroll.viewport(), QPoint(0, 0))


def _in_viewport(scroll: QScrollArea, widget: QWidget) -> bool:
    viewport = scroll.viewport()
    if viewport is None or viewport.height() <= 0:
        return False
    return viewport.rect().intersects(QRect(_offset(scroll, widget), widget.rect().size()))


def _shrink_rows_above(rows: list[QWidget], height: int = 20) -> None:
    """把目标上方那几行变矮：内容高度变了，目标在视口里的位置也跟着变。"""
    for row in rows[:TARGET]:
        row.setFixedHeight(height)


def test_a_second_layout_settlement_is_followed():
    """定位算在第一步布局上之后内容又变了：目标必须被重新滚进视野。"""
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, TARGET)
        _pump(80)
        assert _in_viewport(scroll, rows[TARGET])
        first = _offset(scroll, rows[TARGET])

        _shrink_rows_above(rows)
        _pump(80)

        assert _in_viewport(scroll, rows[TARGET]), (
            "上方格子变矮后目标已经掉出视口，定位没有跟着结算信号重算："
            f"y={_offset(scroll, rows[TARGET]).y()}"
        )
        assert _offset(scroll, rows[TARGET]).y() <= first.y(), (
            "重算之后目标应该回到视口上沿附近（内容变短，绝对位置只会上移）"
        )
    finally:
        scroll.close()


def test_a_change_after_the_settle_window_does_not_steal_the_scroll():
    """静默超过 SETTLE_MS 说明这次定位已经结束：之后的布局变化不再接管滚动。"""
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, TARGET)
        _pump(80)
        assert _in_viewport(scroll, rows[TARGET])

        # 用户的滚动（定位窗口已经过期，这里再动内容不许把人拽回去）
        _pump(reveal_mod.SETTLE_MS + 120)
        bar = scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        _pump(40)
        assert not _in_viewport(scroll, rows[TARGET])

        _shrink_rows_above(rows)
        _pump(80)

        # 内容变短会把滚动值夹下来（那是 Qt 的夹取，不是定位），但目标**不许**被重新滚进来
        assert not _in_viewport(scroll, rows[TARGET]), (
            "定位窗口结束后仍把滚动拽回目标："
            f"y={_offset(scroll, rows[TARGET]).y()} value={bar.value()}"
        )
    finally:
        scroll.close()


def test_a_destroyed_target_is_dropped_instead_of_raising():
    """目标格被销毁（会话重载/清空）时只许安静放弃，不许抛。"""
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, TARGET)
        _pump(60)

        rows[TARGET].deleteLater()
        _pump(60)
        _shrink_rows_above(rows)   # 范围变化会再碰一次那个已经死掉的格
        _pump(60)
        reveal.reveal(rows[1:], TARGET)   # 后续定位照常可用
        _pump(60)
    finally:
        scroll.close()


def test_empty_and_out_of_range_targets_do_not_raise():
    """没有气泡时什么都不做；序号越界夹到最末一格。"""
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal([], 3)           # 空表：早退
        _pump(40)
        reveal.reveal(rows, ROWS + 50)  # 越界：夹到最后一行
        _pump(80)
        assert _in_viewport(scroll, rows[-1]), (
            "越界序号应夹到最末一格："
            f"y={_offset(scroll, rows[-1]).y()}"
        )
    finally:
        scroll.close()
