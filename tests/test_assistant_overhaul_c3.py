"""C3 以实际可见的摘要、位置、输出和选择为准。"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QLabel, QToolButton  # noqa: E402

from pet.assistant import cards  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _pump_until, _send, app  # noqa: E402


def tool(i=1, **changes):
    return dict(dict(turn_id='t', operation_id=str(i), text=f'读取 文档{i}.md',
                     tool_name='fs.read', outcome='succeeded'), **changes)


def test_action_survives_window_and_elision():
    bar = cards.StepBar()
    try:
        bar.resize(240, 24)
        bar.upsert_tool(dict(turn_id='t', operation_id='0'))
        assert bar.toggle.text() == '1 步'
        target = '读取 ' + '目录/' * 60 + '结论.md'
        bar.upsert_tool(tool(text=target))
        for i in range(2, 7):
            bar.upsert_tool(tool(i))
        app.processEvents()
        assert len(bar.steps()) == 4
        assert '读取' in bar.toggle.text() and '结论.md' in bar.toggle.text()
        assert '7 步' in bar.toggle.text() and target in bar.toggle.accessibleDescription()
        assert bar.toggle_arrow.geometry().right() < 240
    finally:
        bar.close()


def test_restored_action_omits_machine_state():
    bar = cards.StepBar()
    try:
        bar.add_line('fs.read · succeeded · 要点.md')
        assert '读' in bar.toggle.text() and '要点.md' in bar.toggle.text()
        assert 'succeeded' not in bar.toggle.text()
        assert bar.lines() == ['fs.read · succeeded · 要点.md']
    finally:
        bar.close()


def test_preview_scrolls_to_original_and_tick_keeps_selection():
    now = [0]
    bar = cards.StepBar(expanded=True, clock=lambda: now[0])
    try:
        raw = '一\n二\n三\n四\n最后一行'
        bar.upsert_tool(tool(summary=raw))
        bar.upsert_tool(tool(2, state='started', outcome=''))
        bar.findChild(QToolButton, 'assistant-step-output').click()
        app.processEvents()
        log = bar.findChild(cards.InlineLog)
        assert log.isVisible() and log.toPlainText() == raw
        assert log.height() <= 56 and log.verticalScrollBar().maximum() > 0
        assert any('还有 2 行' in label.text() for label in bar.findChildren(QLabel))
        log.selectAll()
        now[0] = 2
        bar.tick_elapsed()
        assert bar.findChild(cards.InlineLog) is log and log.textCursor().hasSelection()
        assert any('2 秒' in label.text() for label in bar.findChildren(QLabel))
    finally:
        bar.close()
