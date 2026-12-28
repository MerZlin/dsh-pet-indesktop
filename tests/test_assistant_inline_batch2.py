from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtTest import QTest

from pet.assistant import cards as cards_mod
from pet.assistant import theme
from pet.assistant.task_tree import ChildRow
from tests import test_assistant_background_view as background
from tests.test_assistant_panel import _pump_deferred

background_card = background.background_card


def test_background_does_not_repeat_age_or_state(background_card):
    card, row = background_card()
    text = background._visible_background_text(card)
    ages = re.findall(r"(?:已运行|已跑|已)\s*65\s*秒", text)
    print(f"background: ages={len(ages)}, running={text.count('进行中')}")
    assert not ages, text
    # 2026-11-21：行右侧**允许**把运行状态说成一句话（图形 + 一个词），但只许出现一次，
    # 而且不许多出一句"已运行 65 秒"那种把秒数重复一遍的句子。
    assert text.count("进行中") == 1, text
    assert row.lifetime_label.text() == "65 秒"
    assert "状态" not in text, text
    assert row.log.font().pixelSize() == theme.AUX_PX
    metrics = QFontMetrics(row.log.font())
    assert metrics.horizontalAdvance("iiii") == metrics.horizontalAdvance("WWWW") > 0
    assert row.log.palette().text().color() != row.detail_label.palette().windowText().color()


def test_background_stop_stays_on_row_and_retain_moves_to_output(background_card):
    _, row = background_card()
    assert row.stop_button.geometry().right() == row.contentsRect().right()
    assert row._detail.isAncestorOf(row.retain_button)
    assert row.retain_button.isVisible()
    row.expand_button.click()
    assert row.stop_button.isVisible() and not row.retain_button.isVisible()


@pytest.mark.parametrize(("service", "state", "token", "color"), [
    ({"state": "exited", "exitCode": 0}, "done", "SUCCESS", theme.SUCCESS),
    ({"state": "exited", "exitCode": 1}, "failed", "INLINE_FAILURE", "#A33D43"),
    ({"state": "unknown"}, "stopped", "INK_3", theme.INK_3),
])
def test_status_tokens_reach_the_visible_palette(background_card, service, state, token, color):
    """状态图形画成哪个形态、用哪个令牌色——**图形**判据，不再看字符。"""
    _, row = background_card(**service)
    if token:
        assert theme.TOKENS.get(token) == color
    assert row.glyph_state() == state, (row.glyph_state(), state)
    assert row.status_glyph.isVisible()
    assert QColor(row.status_glyph.color()) == QColor(color)


@pytest.fixture
def approval_clipboard():
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance()
    assert application.platformName() == "offscreen"
    clipboard = application.clipboard()
    clipboard.setText("synthetic clipboard sentinel")
    yield clipboard
    clipboard.clear()
