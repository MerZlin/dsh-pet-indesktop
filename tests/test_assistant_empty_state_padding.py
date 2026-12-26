# -*- coding: utf-8 -*-
"""空态在内容区垂直居中，短窗口也不裁切。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication, QBoxLayout  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])
VIEWS = ((940, 680), (860, 580))


def _panel_at(tmp_path, width: int, height: int):
    config = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(config, service=service)
    panel.resize(width, height)
    panel.show()
    panel.resize(width, height)
    _pump_deferred()
    return panel


def test_the_welcome_block_is_centered_in_both_viewports(tmp_path):
    for width, height in VIEWS:
        panel = _panel_at(tmp_path, width, height)
        try:
            empty = panel.empty_state
            holder = empty._holder
            viewport = panel.empty_page.viewport()
            center = holder.mapTo(viewport, holder.rect().center()).y()
            assert abs(center - viewport.rect().center().y()) <= 24, (width, height, center)
            assert empty.layout().contentsMargins().bottom() == 28
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_the_welcome_block_is_not_clipped_at_either_viewport(tmp_path):
    for width, height in VIEWS:
        panel = _panel_at(tmp_path, width, height)
        try:
            empty = panel.empty_state
            margins = empty.layout().contentsMargins()
            holder = empty._holder
            free_h = empty.height() - margins.top() - margins.bottom()
            assert holder.height() <= free_h, (
                f"{width}×{height}：建议列 {holder.height()}px 超过可用高 {free_h}px")
            assert panel.empty_page.verticalScrollBar().maximum() == 0, (
                f"{width}×{height}：空态被夹成滚动了")
            holder_bottom = holder.mapTo(empty, QPoint(0, holder.height())).y()
            assert holder_bottom <= empty.height() - margins.bottom(), (width, height, holder_bottom)
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_wide_empty_state_uses_a_work_row_and_narrow_stacks(tmp_path):
    panel = _panel_at(tmp_path, 1440, 900)
    try:
        empty = panel.empty_state
        assert empty._work_row.direction() == QBoxLayout.Direction.LeftToRight
        first_suggestion = empty.suggestions[0]
        assert empty.title.mapTo(empty, QPoint()).x() < first_suggestion.mapTo(empty, QPoint()).x()
        assert "Tab" in panel.input.toolTip()
        for row in empty.suggestions:
            title = row.title_label.rect().translated(row.title_label.mapTo(row, QPoint()))
            assert row.detail_label.isHidden() and row.toolTip() == row.detail()
            assert row.rect().contains(title)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

    panel = _panel_at(tmp_path, 940, 680)
    try:
        assert panel.empty_state._work_row.direction() == QBoxLayout.Direction.LeftToRight
        for row in panel.empty_state.suggestions:
            title = row.title_label.rect().translated(row.title_label.mapTo(row, QPoint()))
            assert row.detail_label.isHidden() and row.toolTip() == row.detail()
            assert row.rect().contains(title)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

    panel = _panel_at(tmp_path, 860, 580)
    try:
        empty = panel.empty_state
        assert empty._work_row.direction() == QBoxLayout.Direction.TopToBottom
        margins = empty.layout().contentsMargins()
        left = empty._holder.mapTo(empty, QPoint()).x()
        right = left + empty._holder.width()
        assert left >= margins.left()
        assert right <= empty.width() - margins.right()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_hint_reads_on_one_line_at_the_wide_tiers(tmp_path):
    """说明那一句在 940 / 1440 要**一行读完**（块的自然宽度按真实字体量出来）。

    改前 holder 的 sizeHint 只有 320：那一句 24 个字被挤成两行，读起来像"没写完"。
    块宽按 `QFontMetrics` 量出的文字宽度定，不写死数字；窄窗（860）放不下时允许折行，
    但整块仍在内容列里居中、不裁字、不出滚动条。
    """
    for width, height in ((1440, 900), (940, 680)):
        panel = _panel_at(tmp_path, width, height)
        try:
            empty = panel.empty_state
            holder = empty._holder
            metrics = QFontMetrics(empty.hint.font())
            need = metrics.boundingRect(empty.hint.text()).width()
            assert holder.width() >= need, (width, holder.width(), need)
            assert empty.hint.isHidden()
            assert holder.width() <= asst_cards.SUGGESTION_COLUMN_WIDTH
            # 仍然居中
            margins = empty.layout().contentsMargins()
            left = holder.mapTo(empty, QPoint(0, 0)).x()
            right = left + holder.width()
            assert abs((left - margins.left()) - (empty.width() - margins.right() - right)) <= 2
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()
