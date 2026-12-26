"""C3 以实际可见的摘要、位置、输出和选择为准。"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QLabel, QToolButton  # noqa: E402

from pet.assistant import cards  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until, _send, app  # noqa: E402


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv('DSH_PET_ASSISTANT_ENGINE', 'off')
    p, service, _ = _panel(tmp_path)
    p.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    p.show()
    app.processEvents()
    try:
        yield p, service
    finally:
        p.close()
        _pump_deferred()


def tool(i=1, **changes):
    return dict(dict(turn_id='t', operation_id=str(i), text=f'读取 文档{i}.md',
                     tool_name='fs.read', outcome='succeeded'), **changes)


@pytest.mark.parametrize('width,height', [(860, 580), (940, 680), (1440, 900)])
def test_short_trace_anchors_the_full_width_hit_target(panel, width, height):
    p, service = panel
    p.resize(width, height)
    rid = _send(p, service)
    b = p._bubbles[-1]
    b.upsert_tool(tool(summary='一\n二\n三\n四'))
    service.finished.emit(rid, '内容在这里。')
    assert _pump_until(lambda: b.body.isVisible() and not p._busy)
    bar = b.steps
    toggle = bar.toggle
    margins = bar._layout.contentsMargins()
    expected_height = toggle.height() + margins.top() + margins.bottom()
    assert toggle.isVisible() and bar.height() == expected_height
    assert '读取 文档1.md' in toggle.text() and '1 步' in toggle.text()
    assert '文档1.md' in toggle.accessibleDescription()
    assert 0 <= bar.toggle_arrow.x() - toggle.fontMetrics().horizontalAdvance(toggle.text()) <= 12
    assert toggle.width() == bar.width() - margins.left() - margins.right()
    anchor = toggle.mapTo(b, QPoint())
    assert anchor.x() == bar.mapTo(b, QPoint()).x() + margins.left()
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton, pos=QPoint(toggle.width()-2, 12))
    assert _pump_until(lambda: bar._rows_host.isVisible() and bar.height() > 40)
    assert toggle.mapTo(b, QPoint()) == anchor
    assert bar._rows_host.y() >= toggle.height()
    row = bar._rows[0]
    header = row.layout().itemAt(0).widget()
    assert toggle.height() == row.height() == header.height() == cards.ACTION_ROW_HEIGHT == 28
    output = row.findChild(QToolButton, 'assistant-step-output')
    output.click()
    log = row.findChild(cards.InlineLog)
    assert _pump_until(lambda: log.isVisible() and row.height() >= header.height() + log.height())
    assert header.height() == toggle.height() == 28
    assert log.mapTo(row, QPoint()).y() >= header.height()
    output.click()
    assert _pump_until(lambda: row.height() == 28)
    QTest.keyClick(toggle, Qt.Key.Key_Space)
    assert bar.collapsed()


def test_empty_one_question_and_live_capability_width(panel):
    p, _ = panel
    empty = p.empty_state
    assert 72 <= empty.sigil.width() <= cards.EMPTY_SIGIL_WIDTH
    assert empty.title.text().endswith('？') and '？' not in p.input.placeholderText()
    assert '/' in p.input.placeholderText()
    p.config.set('chat_agent_exec', False)
    empty.apply_capabilities(p.config)
    assert '操作电脑' not in empty.hint.text()
    assert empty._holder.minimumWidth() <= cards.SUGGESTION_COLUMN_WIDTH
    assert "Shift+Enter" in p.input.toolTip()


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


def test_stream_preserves_selection_and_local_code_scroll(panel):
    p, service = panel
    rid = _send(p, service)
    b = p._bubbles[-1]
    source = '    data = "' + 'x' * 500 + '"  \n'
    service.delta.emit(rid, '选中这句话。\n\n' + '长文内容。\n\n' * 48 + '```python\n' + source + '```\n')
    scroll = p.conversation.verticalScrollBar()
    assert _pump_until(lambda: scroll.maximum() > 100 and scroll.value() == scroll.maximum())
    code = b.findChild(cards.CodeBlock)
    assert code.view.horizontalScrollBar().maximum() > 0
    assert p.conversation.horizontalScrollBar().maximum() == 0
    code.copy_button.click()
    assert app.clipboard().text() == source
    code.view.horizontalScrollBar().setValue(42)
    b.body.setSelection(0, 2)
    anchor = scroll.value()
    service.delta.emit(rid, '\n新段落\n\n' * 10)
    assert _pump_until(lambda: scroll.maximum() > anchor)
    assert scroll.value() == anchor
    assert b.body.selectedText() == '选中'
    assert b.findChild(cards.CodeBlock) is code and code.view.horizontalScrollBar().value() == 42


def test_long_parameter_wraps_in_place_and_keeps_tail(panel):
    p, service = panel
    p.resize(860, 580)
    _send(p, service)
    b = p._bubbles[-1]
    target = '资料目录/' * 23 + '要点.md'
    b.upsert_tool(tool(text='读取 ' + target, summary='正文'))
    b.steps.toggle.click()
    text = b.steps.findChild(QLabel, 'assistant-step-text')
    assert text.wordWrap()
    assert _pump_until(lambda: text.isVisible() and text.height() > 24)
    assert target in text.text()
    more = b.steps.findChild(QToolButton, 'assistant-step-output')
    assert more.width() >= 24 and '展开' in more.accessibleName()
    more.click()
    assert '收起' in more.accessibleName()
    assert p.conversation.horizontalScrollBar().maximum() == 0


def test_selected_code_survives_more_lines(panel):
    p, service = panel
    rid = _send(p, service)
    b = p._bubbles[-1]
    service.delta.emit(rid, '```python\n' + 'line = 42\n' * 70)
    assert _pump_until(lambda: bool(b.code_blocks()))
    block = b.code_blocks()[0]
    block.view.selectAll()
    original = block.view.textCursor().selectedText()
    service.delta.emit(rid, 'last = True\n```')
    assert _pump_until(lambda: 'last' in block.code())
    assert block.view.textCursor().selectedText() == original
