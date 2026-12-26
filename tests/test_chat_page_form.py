"""Measure the Qt conversation surface, not a mock widget or HTML replica."""
import os
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QPalette, QTextLayout
from PySide6.QtWidgets import QAbstractButton, QLabel, QPlainTextEdit, QWidget

from pet.assistant import background_view, theme
from pet.assistant.activity_dock import StatusGlyph
from pet.assistant.harness_lane import HarnessLane, close_lane
from pet.assistant.panel import AssistantPanel
from pet.config import Config
from pet.harness_client import SessionIdentity
from tests.test_assistant_background_view import _FakeClient, _service_wire
from tests.test_assistant_panel import _FakeService, _pump_deferred, _pump_until, app


@pytest.fixture
def conversation(tmp_path):
    config = Config(base=tmp_path)
    config.set('assistant_harness_engine', 'off')
    panel = AssistantPanel(config, service=_FakeService())
    panel.resize(1440, 900)
    panel.show()
    panel._add_bubble('user', '预览项目笔记。')
    lane = HarnessLane(panel)
    client = _FakeClient(services=[_service_wire()])
    identity = SessionIdentity(profile_id='profile:p', backend_id='backend:b', session_id='session:s', branch_id='branch:main')
    lane.assistant = lambda: SimpleNamespace(client=lambda: client, identity=lambda _: identity)
    lane.refresh_background_services()
    assert _pump_until(lambda: lane._background_panel is not None, 5)
    row, = lane._background_panel.row_widgets()
    app.processEvents()
    try:
        yield panel, row
    finally:
        close_lane(panel)
        panel.close()
        _pump_deferred()


def visible_text(root):
    return [(widget, widget.text() if isinstance(widget, QLabel) else widget.toPlainText())
            for widget in root.findChildren(QWidget)
            if isinstance(widget, (QLabel, QPlainTextEdit)) and widget.isVisible()]


def token(value):
    """主题令牌 → Qt 给的那个字符串。

    `theme` 里写的是大写十六进制，`QColor.name()` 给的是小写；不归一化就会变成
    "同一个颜色不等于它自己"。颜色**只许从令牌取**，测试里不再抄字面量：上一版抄的
    正是迁移前的旧色板（`#3B5BDB`），色板一换这条守卫就红，而红的原因不是形态坏了。
    """
    return value.lower()


def test_action_row_height_has_one_truth(conversation):
    """同一处动作行只有**一个**行高真值：`theme.ACTION_ROW_HEIGHT`。

    这条守卫钉的是一次真冲突（2026-11-21）：QSS 把 `#assistant-inline-disclosure`
    钉成 `min-height/max-height: 28px`，而 Python 侧 `setFixedHeight(ROW_HEIGHT)`
    是令牌的 24 —— 样式表赢，于是同一行里展开按钮 28、紧挨着的「停止」24，整行被
    最高的那个撑到 28，`cards.py` 里所有 `setFixedHeight(ACTION_ROW_HEIGHT)` 全被压掉。
    断言只读令牌、不抄字面量：令牌一改（24 → 什么），这里是跟着走而不是假红。
    """
    _, row = conversation
    app.processEvents()
    height = theme.ACTION_ROW_HEIGHT
    assert row.expand_button.height() == height, (
        '展开按钮', row.expand_button.height(), '令牌', height)
    assert row.stop_button.height() == height, (
        '同一行的「停止」', row.stop_button.height(), '令牌', height)
    assert row.expand_button.height() == row.stop_button.height(), (
        '同一行两种行高', row.expand_button.height(), row.stop_button.height())
    assert row.height() == height, ('整行', row.height(), '令牌', height)


def test_background_action(conversation):
    panel, row = conversation
    title = ' '.join(label.text() for label in row.expand_button.findChildren(QLabel)
                     if label.isVisible() and label is not row.lifetime_label)
    assert row.expand_button.height() == theme.ACTION_ROW_HEIGHT
    # 2026-11-21：行里是「命令 + 运行状态」两段，不再有 `运行(...)` 的调试括号；
    # 状态图形是自绘画的，颜色仍取 INLINE_ACTIVE 令牌。
    assert title.strip() == 'python -m http.server 进行中', title
    assert not re.search(r'运行\(|已交付|已派出|本轮|到期会停止', title), title
    assert row.status_glyph.color().upper() == token(theme.INLINE_ACTIVE).upper(), (
        "运行中的状态图形是主色（INLINE_ACTIVE），不是随便一档灰蓝")
    assert not row.is_expanded()
    assert not any(re.search(r'\bpid\b|task:|证据行|额度', text) for _, text in visible_text(row))
    assert row.stop_button.parentWidget() is row and not row.retain_button.isVisible()
    row.expand_button.click()
    app.processEvents()
    detail = '\n'.join(text for _, text in visible_text(row._detail))
    if os.getenv('CHAT_FORM_ABLATE') == 'label':
        label = QLabel('命令', row._detail)
        label.setObjectName('regression-command-label')
        row._detail.body.addWidget(label)
        detail = '\n'.join(text for _, text in visible_text(row._detail))
    assert not re.search('命令|状态|标准输出|错误输出|用量|时限', detail), detail
    assert 'serving' in detail and 'pid 4242' in detail
    assert (row.log.mapTo(row, QPoint()).x() - row.expand_button.mapTo(row, QPoint()).x()
            == theme.ACTIVITY_SECTION_PAD + StatusGlyph.SIZE
            + background_view.ROW_GLYPH_GAP), "明细文字对齐到命令那一列（缩进 = 内距 + 图形 + 间隙）"
    assert not row._detail.findChildren(QWidget, 'assistant-inline-disclosure')
    assert row.log.font().pixelSize() == 13 and row.log.height() <= 200
    composer = panel.findChild(QWidget, 'assistant-composer')
    origin = composer.mapTo(panel, QPoint())
    gap = QRect(origin.x(), origin.y() - 80, composer.width(), 80)
    # 2026-11-21 结构（用户口径）：输入框上方那条带子现在归**活动坞**——待办、子任务与
    # 后台服务都是运行事实，不冒充助手说过的话。所以原来的"带子里一个字都没有"换成两条更
    # 强的判据：① 消息流一个字都不许伸进这条带子（原来的意图原样保留）；② 这条带子里的
    # 东西只准是坞里的，而且坞整个排在输入框上方（不是浮层、不是消息、不是重挂父级）。
    assert not [text for widget, text in visible_text(panel.conversation_body)
                if text.strip() and gap.intersects(
                    widget.rect().translated(widget.mapTo(panel, QPoint())))]
    dock = panel.activity_dock
    dock_top = dock.mapTo(panel, QPoint()).y()
    dock_bottom = dock_top + dock.height()
    assert dock.isVisibleTo(panel), "后台服务在跑，坞却藏着"
    assert dock_bottom <= origin.y(), (dock_bottom, origin.y())
    docked = [(widget, text) for widget, text in visible_text(dock) if text.strip()]
    assert docked, "后台服务一栏没有在坞里画出任何内容"
    assert all(dock.isAncestorOf(widget) for widget, _ in docked)
    strays = [(widget.objectName(), text) for widget, text in visible_text(panel)
              if text.strip() and not dock.isAncestorOf(widget)
              and gap.intersects(widget.rect().translated(widget.mapTo(panel, QPoint())))]
    assert not strays, strays


def _direct_rules(widget, panel):
    """Match explicit widget QSS rules; Qt has no public computed-style API."""
    styles = {}
    for sheet in (panel.styleSheet(), widget.styleSheet()):
        for selectors, body in re.findall(r'([^{}]+)\{([^{}]+)\}', re.sub(r'/\*.*?\*/', '', sheet, flags=re.S)):
            for selector in selectors.split(','):
                match = re.fullmatch(r'(\w+)?(?:#([\w-]+))?(?:\[([\w-]+)="([\w-]+)"\])?', selector.strip())
                if not match:
                    continue
                cls, name, prop, value = match.groups()
                if ((cls and not widget.inherits(cls)) or (name and widget.objectName() != name)
                        or (prop and str(widget.property(prop)).lower() != value)):
                    continue
                styles.update({key.strip(): val.strip() for key, val in
                               re.findall(r'([\w-]+)\s*:\s*([^;]+)', body)})
    return styles


def _rounded_surfaces(root, panel):
    found = []
    for widget in (root, *root.findChildren(QWidget)):
        if not widget.isVisible():
            continue
        styles = _direct_rules(widget, panel)
        radius = styles.get('border-radius', '')
        background = styles.get('background-color', styles.get('background', ''))
        if re.search(r'[1-9]\d*px', radius) and background not in ('', 'transparent', 'none'):
            found.append(widget.objectName())
    return found


def test_message_stream_has_one_rounded_surface(conversation):
    panel, _ = conversation
    root = panel.conversation_body
    if os.getenv('CHAT_FORM_ABLATE') == 'card':
        card = QLabel('回归样例', root)
        card.setObjectName('regression-card')
        card.setStyleSheet('QLabel { background: #F0F1F4; border-radius: 10px; }')
        panel.conversation_layout.insertWidget(0, card)
        card.show()
    assert _rounded_surfaces(root, panel) == ['assistant-bubble']


def test_full_page_has_one_rounded_surface(conversation):
    panel, _ = conversation
    assert _rounded_surfaces(panel.conversation_body, panel) == ['assistant-bubble']
    # 圆角一律读令牌：上一版这里抄的是字面量 6px，令牌改成 `RADIUS_FIELD`（8px）之后
    # 这条守卫红的是"色板/令牌漂了"，不是形态坏了。三个表面一个不多、一个不少：
    # 会话列的「新对话」「搜索」用栏内控件那一档，输入区用它的圆角胶囊档。
    surfaces = {"assistant-new-session": theme.RADIUS_FIELD,
                "assistant-session-search": theme.RADIUS_FIELD,
                "assistant-composer": theme.RADIUS_COMPOSER}
    assert {name: _direct_rules(panel.findChild(QWidget, name), panel)["border-radius"]
            for name in surfaces} == {name: f"{radius}px" for name, radius in surfaces.items()}
    # 令牌自己是"有圆角"的那一档，不是 0——否则上面那条会用一个退化的令牌自证成绿。
    assert theme.RADIUS_FIELD > 0 and theme.RADIUS_COMPOSER > theme.RADIUS_FIELD


def test_page_has_no_private_vocabulary_outside_output(conversation):
    panel, row = conversation
    row.expand_button.click()
    forbidden = re.compile(r'\bpid\b|task:|证据行|额度|本轮|到期会停止|开头部分已保留|Harness|Alt\+M|sessionId|turnId')
    assert not [text for widget, text in visible_text(panel)
                if not row._detail.isAncestorOf(widget) and forbidden.search(text)]


def test_page_text_colors_stay_in_kimi_palette(conversation):
    panel, _ = conversation
    # 判据仍是 CHAT-PAGE-FORM §7 第 8 条（页面文字色 ⊆ 这一份调色板），另加一条它一直
    # 只写在纸上、没落成断言的上限：**同屏不同文字色 ≤ 9 个令牌**。
    #
    # 会随色板迁移漂的只有主色那一档：v3 的 `#3B5BDB` 已经不在调色板里了（现在的主色是
    # `theme.INLINE_ACTIVE` = WATER `#3D5192`），所以它读令牌、不抄字面量——把 `#3B5BDB`
    # 继续留在允许集合里，等于允许一个已经不存在的颜色重新出现。
    allowed = {'#1a1d21', '#3c4149', '#8a9099', '#9aa0a8', token(theme.INLINE_ACTIVE),
               token(theme.INK), token(theme.INK_3), token(theme.INK_4),
               '#c8372d', '#2f8f5b', '#b4740f', '#e6e8ec', '#d8dce2', '#f7f8fa',
               '#f0f1f4', '#edeff3', '#ffffff', token(theme.PRIMARY_DEEP)}
    colors = {widget.palette().color(widget.foregroundRole()).name()
              for widget, text in visible_text(panel) if text.strip()}
    assert colors <= allowed, [(w.objectName(), t) for w, t in visible_text(panel)
                               if w.palette().color(w.foregroundRole()).name() not in allowed]
    assert len(colors) <= 9, sorted(colors)


def test_conversation_has_no_standalone_buttons(conversation):
    panel, row = conversation
    standalone = [
        button.objectName() for button in panel.conversation_body.findChildren(QAbstractButton)
        if button.isVisible() and not row.isAncestorOf(button)
        and not button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    ]
    assert standalone == []


def test_background_retention_is_available_only_with_output(conversation):
    _, row = conversation
    assert row.stop_button.isVisible() and not row.retain_button.isVisible()
    row.expand_button.click()
    assert row.retain_button.isVisible() and row._detail.isAncestorOf(row.retain_button)


def test_tool_output_and_undo_share_real_write_action(conversation):
    panel, _ = conversation
    reply = panel._add_bubble('assistant', '我更新了笔记。')
    reply.upsert_tool(dict(operation_id='write', turn_id='turn:test', tool_name='fs.write',
                           state='committed', outcome='succeeded', text='写入 项目笔记.md',
                           summary='写入了三条待办'))
    reply.set_rewind_available('turn:test', 1)
    reply.steps.expand()
    app.processEvents()
    assert reply.rewind_button.isVisible() and reply.steps.isAncestorOf(reply.rewind_button)
    row = reply.steps.findChild(QWidget, 'assistant-step-row')
    # 行文是「动作 · 参数」（ops5.5 复核 ⑥）：不是 `写入(项目笔记.md)` 那种调用式
    assert any(text == '写入 · 项目笔记.md' for _, text in visible_text(row))
    # 步骤状态是自绘图形（2026-11-21 清账）：不再有字体里的 ✓，也就不会渲染成豆腐块
    from pet.assistant.status_glyph import StatusGlyph

    glyph = row.findChild(StatusGlyph)
    assert glyph is not None and glyph.state() == 'done', (
        glyph.state() if glyph is not None else 'no glyph')
    assert not any(text in {'✓', '●', '○', '✕'} for _, text in visible_text(row))
    row.findChild(QAbstractButton, 'assistant-step-output').click()
    assert any(text == '写入了三条待办' for _, text in visible_text(row))


@pytest.mark.parametrize(('availability', 'expected'), [
    ('no_effect', '不用撤回'), ('uncertain', '可能已经改动'),
])
def test_rewind_precheck_stays_in_conversation(conversation, availability, expected):
    from pet.assistant.harness_rewind import ExecutionRewind

    panel, _ = conversation
    client = SimpleNamespace(read_rewind=lambda *_: {'availability': availability})
    sink = ExecutionRewind(client, None, 'turn:test', lambda *_: None)
    panel._rewind_for = lambda _: sink
    panel._on_rewind_requested('turn:test')
    app.processEvents()
    notice = panel.conversation_body.findChild(QLabel, 'assistant-rewind-notice')
    composer = panel.findChild(QWidget, 'assistant-composer')
    assert notice.isVisible() and notice.height() == 24 and notice.width() >= 520
    assert expected in notice.text() and not panel.state_label.isVisible()
    assert notice.mapTo(panel, notice.rect().bottomLeft()).y() < composer.mapTo(panel, QPoint()).y() - 80
    assert panel.pending_confirmation_dialog() is None


def test_real_child_name_status_and_raw_result(conversation):
    from pet.assistant.task_tree import ChildRow
    from pet.assistant.task_tree_view import SubtaskPanel

    panel, _ = conversation
    tree = SubtaskPanel(panel.activity_dock)
    panel.activity_dock.set_widget("subtasks", tree)
    tree.bind_task_names([dict(tool_name='task.spawn', target='整理三条待办',
                              summary='child task:7-0001 is spawned (3 request(s) reserved, '
                                      '600000 ms wall clock, 300000 ms tool time)')])
    tree.show_rows([ChildRow(task_id='task:7-0001')])
    tree.header.click()
    app.processEvents()
    child, = tree.row_widgets()
    # 标题只有「子任务」+ 真实数量/运行数，任务名只出现在它自己那一行
    assert tree.header_title() == '子任务'
    assert tree.header_meta() == '1 个，1 个在跑', tree.header_meta()
    assert '整理三条待办' not in tree.title_text()
    assert tree.header.glyph.color().upper() == token(theme.INLINE_ACTIVE).upper(), (
        "子任务在跑 = 主色状态图形（与后台服务行同一档令牌）")
    assert child.expand_button.height() == theme.ACTION_ROW_HEIGHT
    assert child.text_label.text() == '整理三条待办'
    child.expand_button.click()
    assert not re.search('fs[.]read|成功|失败 ·|tool_|用量|时限', child.detail_text())
