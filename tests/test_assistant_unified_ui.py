from PySide6.QtCore import Qt
from PySide6.QtGui import QTextLayout
from PySide6.QtWidgets import QAbstractButton, QLabel, QWidget

from pet.assistant import theme
from pet.assistant import cards as asst_cards
from pet.assistant.background_view import ROW_HEIGHT
from pet.assistant.cards import AssistantBubble
from pet.assistant.chrome import Chevron
from pet.assistant.settings_host import CATEGORY_DRAWER
from pet.assistant.settings_visual import SHORT_WIDTH
from tests.test_assistant_panel import _FakeService, _pump_deferred, app
from pet.assistant.panel import AssistantPanel
from pet.config import Config


def test_diagnostics_has_no_verification_switch(tmp_path):
    config = Config(base=tmp_path)
    config.set('assistant_harness_verify', 'artifacts')
    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.show()
        panel.open_settings()
        panel.settings_host.select(CATEGORY_DRAWER)
        app.processEvents()
        assert not any('独立核验这一轮' in label.text()
                       for label in panel.settings_host.findChildren(QLabel))
        assert config.get('assistant_harness_verify') == 'artifacts'
    finally:
        panel.close()
        _pump_deferred()


def test_shared_row_and_short_control_tokens():
    """这两档"共享令牌"只有一处真源，不是各页各抄一个数。

    P0 把动作/字段行高收成一个令牌 `theme.ACTION_ROW_HEIGHT = 28`（CHAT-PAGE-FORM §7
    第 10 条：折叠态动作行 28px），`background_view.ROW_HEIGHT` 与
    `cards.ACTION_ROW_HEIGHT` 必须是**同一个**值，不许谁再抄一份字面量——上一版这条
    用例钉的就是字面量 28，令牌一收口它就变成"旧值 vs 新值"的对账，不再守任何关系。
    """
    assert theme.ACTION_ROW_HEIGHT == 28
    assert ROW_HEIGHT == asst_cards.ACTION_ROW_HEIGHT == theme.ACTION_ROW_HEIGHT
    assert SHORT_WIDTH == 280


def test_tool_disclosure_does_not_make_a_message_header():
    bubble = AssistantBubble('assistant', '找到项目笔记。')
    bubble.upsert_tool(dict(operation_id='read', turn_id='turn:test', tool_name='fs.read',
                            state='committed', outcome='succeeded', text='读取 项目笔记.md',
                            summary='原始输出'))
    bubble.steps.expand()
    bubble.show()
    try:
        app.processEvents()
        bubble._hovered = False
        if app.focusWidget() is not None:
            app.focusWidget().clearFocus()
        bubble._sync_action_row()
        assert bubble.avatar.isVisible()
        assert not any(head.isVisible() for head in bubble.findChildren(QWidget, 'assistant-bubble-head'))
        assert not bubble.copy_button.isHidden()
        assert bubble.copy_button.graphicsEffect().opacity() == 0.0
        assert bubble.copy_button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        toggle = bubble.findChild(QAbstractButton, 'assistant-step-output')
        arrow = toggle.findChild(Chevron)
        assert toggle.text() == "" and arrow.angle() == 90
        assert not bubble.steps.toggle.isHidden()
        assert "收起" in bubble.steps.toggle.text()
        assert bubble.steps.toggle_arrow.angle() == 270
        toggle.click()
        assert arrow.angle() == 270
        bubble.steps.collapse()
        assert not bubble.steps.toggle.isHidden(), "折叠后仍要有重新展开的入口"
    finally:
        bubble.close()


def test_runtime_glyphs_render():
    for glyph in '●✓✕○■⌄⌃':
        layout = QTextLayout(glyph, app.font())
        layout.beginLayout()
        layout.createLine()
        layout.endLayout()
        indices = [index for run in layout.glyphRuns() for index in run.glyphIndexes()]
        assert indices and all(indices), glyph
