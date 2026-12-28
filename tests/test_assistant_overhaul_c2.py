"""C2 顶栏选择、取消、窄窗与用量的离屏回归。"""
from __future__ import annotations

import pytest

pytest.importorskip('PySide6')
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu

from pet.assistant import context_ring, harness_session, mode_chip, model_switcher
from pet.assistant.harness_usage import TurnTotals
from tests.test_assistant_context_ring import _close
from tests.test_assistant_model_menu_grouping import Connection, Panel, _document
from tests.test_assistant_panel import _send
import sys

SIZES = ((860, 580), (940, 680), (1440, 900))
TITLE = '十二月项目归档清单与数据核对结果汇总和资料整理工作进度记录第二版'
MODEL = 'deepseek-' + 'production-' * 6 + 'v4-pro'


def settle():
    for _ in range(6):
        QApplication.processEvents()


def reading(window=128000):
    return context_ring.ContextComposition(system=5000, tools=2000, history=3000, tail=2000,
                                          estimated=True, window=window)


def test_custom_permission_clears_previous_check():
    menu = mode_chip.ModeChipMenu()
    menu.set_mode('workspace')
    menu.set_mode(mode_chip.MODE_CUSTOM)
    assert menu.mode() == mode_chip.MODE_CUSTOM
    assert not any(b.isChecked() for b in menu.buttons().values())


@pytest.mark.parametrize('window', [None, 10000])
def test_estimate_survives_unknown_window_and_overflow(window):
    composition = reading(window)
    _, percent, _, basis = context_ring.sheet_head(composition)
    assert '估算' in basis
    assert ('窗口未知' in basis) == (window is None)
    assert percent == ('约 120%' if window else '')
    assert '约' in context_ring.role_text('核对', composition, has_totals=True)
