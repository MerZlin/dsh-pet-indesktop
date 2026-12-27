# -*- coding: utf-8 -*-
"""ops5.5（第三方 UI 专项评审）落在助手消息格上的八条缺陷的机器判据。

评审依据是 13 张真平台截图 + 代码/QSS 对照，八条缺陷各占一节：

1. **内容凭空右移**：失败/停下态给整格加内边距，正文左边缘四态不一致（屏上没有任何
   容器能解释这次位移）；
2. **空态灰方块**：64px 头像上画外圈，被控件边界裁成一块圆角浅灰蓝方块；
3. **行高错**：`markdown_view` 的 165% 在 Qt 里乘的是字体行距（雅黑 14px = 18px），
   实际 29.7px ≈ 2.12 倍字号，比列表行距（25px）还大；
4. **复制要两步**：回答的「复制」不在正文后常驻，`⋯` 是 13px 文字字符且位置随正文漂；
5. **头像与正文脱节**：没有步骤时卡头仍占一条 28px + 7px 通道；
6. **失败说四遍**：步骤节点里塞了原始报错全文；
7. **空态承诺过头**：没连模型时仍写「说一句就好」；
8. **建议列宽/箭头/换行**：列顶到 680（仍不超过正文列）、箭头被 stretch 推远、
   标题与说明关掉了换行并用固定 38px 高度裁字。

判据只读**上屏事实**（几何、可见文本、样式表、控件属性），不读私有实现细节以外的
东西；能力事实一律不联网、不读凭据（见第 7 节）。
"""

from __future__ import annotations

import os
import re
import socket
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QWidget  # noqa: E402

from pet import http_util  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.chrome import Chevron  # noqa: E402
from pet.config import Config  # noqa: E402
import sys

app = QApplication.instance() or QApplication([])

FOUR_STATES = (
    asst_cards.STATE_STREAMING,
    asst_cards.STATE_DONE,
    asst_cards.STATE_FAILED,
    asst_cards.STATE_STOPPED,
)


def _pump() -> None:
    from tests.test_assistant_panel import _pump_deferred

    _pump_deferred()


def _panel(tmp_path):
    from tests.test_assistant_panel import _panel as build

    return build(tmp_path)


def _shown_texts(widget) -> str:
    """这一格里**屏幕上看得到**的全部文字（隐藏控件不算）。"""
    parts = [label.text() for label in widget.findChildren(QLabel)
             if not label.isHidden() and label.text().strip()]
    return "\n".join(parts)


def _without_model(config: Config) -> None:
    """把当前 provider 的模型名与地址清空（只动配置块，不碰凭据与网络）。"""
    settings = config.chat_settings()
    provider = settings.active_config
    provider.model = ""
    provider.base_url = ""
    config.set_chat_settings(settings)


def _with_model(config: Config, *, model: str = "deepseek-v4-flash",
                base_url: str = "https://api.deepseek.com") -> None:
    """把上一条清掉的模型名与地址填回去（反方向守卫用：判据不许变成常显）。"""
    settings = config.chat_settings()
    provider = settings.active_config
    provider.model = model
    provider.base_url = base_url
    config.set_chat_settings(settings)


# ---------------------------------------------------------------- 1. 四态同一条线
def test_all_four_states_keep_the_body_on_the_same_left_edge():
    """P0：失败/停下态不许给整格加内边距——正文左边缘四态落在同一条线上。

    左右必须是 0；有运行态行的失败/停下从顶部开始，普通正文仍按头像中线留度量空白。
    """
    lefts = {}
    tops = {}
    for state in FOUR_STATES:
        bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "做完了。")
        try:
            bubble.setStyleSheet(theme.stylesheet(None))
            bubble.set_state(state)
            margins = bubble.surface.layout().contentsMargins()
            assert (margins.left(), margins.right()) == (0, 0), f"{state}: {margins}"
            bubble.resize(700, 220)
            bubble.show()
            _pump()
            lefts[state] = bubble.body.mapTo(bubble, QPoint(0, 0)).x()
            tops[state] = bubble.surface.layout().contentsMargins().top()
        finally:
            bubble.hide()
            bubble.deleteLater()
    assert len(set(lefts.values())) == 1, lefts
    assert tops["done"] == tops["streaming"]
    assert tops["failed"] == tops["stopped"] == 0, tops


# ---------------------------------------------------------------- 2. 空态无光圈
def test_the_empty_state_uses_the_shared_impression_clock(tmp_path):
    """空态小印记共享事件时钟，不围绕角色头像或曲线构图。"""
    state = asst_cards.AssistantEmptyState(config=Config(base=tmp_path))
    try:
        assert 72 <= state.sigil.width() <= asst_cards.EMPTY_SIGIL_WIDTH
        assert state.sigil.clock() is state.field.clock()
    finally:
        state.deleteLater()
        _pump()


# ---------------------------------------------------------------- 3. 行高
def test_the_assistant_body_retunes_the_shared_line_height():
    """P0：助手侧要把 165% 换成本宿主适用的比例；聊天窗共用的渲染器**不动**。

    body 上的比例在 Qt 富文本里是**逐行生效**的（`line-height` 乘字体行距），所以这一个
    数字就是屏上的行距（实测口径见 `cards._HOST_LINE_HEIGHT` 的注释）。正文里的**每一段**
    也各带一份（P0-2：Qt 的块级行高只落到第一个块上，见下一条用例）。
    """
    from pet.chat.markdown_view import markdown_to_html

    assert "line-height:165%" in markdown_to_html("第一行\n第二行"), "聊天窗口径不许改"
    html = asst_cards._workbench_html("第一行\n第二行")
    assert "165%" not in html
    assert "line-height:128%" in html


def test_only_paragraphs_carry_the_host_ratio_and_lists_do_not():
    """P0-2：每一段正文自带比例；`li` 不注入（列表不是正文，注入会把列表撑松）。

    为什么非注入段落级不可：Qt 富文本的块级行高**只落到第一个块**上（真平台实测两段
    折行正文：第一段 23.03px、第二段 18.0px），body 那一份管不到后面的段落。
    """
    html = asst_cards._workbench_html("第一段\n\n第二段\n\n- 第一项\n- 第二项")
    paragraphs = re.findall(r'<p style="[^"]*">', html)
    assert len(paragraphs) == 2, html[:600]
    assert all(item.startswith('<p style="line-height:128%;') for item in paragraphs), paragraphs
    items = re.findall(r'<li style="[^"]*">', html)
    assert len(items) == 2, html[:600]
    assert not [item for item in items if "line-height" in item], items


def test_the_line_height_retune_leaves_the_body_text_alone():
    """P2-8：用户正文里写到 `line-height:165%` 这个字面量时，只许改 body 那一份。

    旧实现是整份 HTML 的 `str.replace`，正文里的那一份也被改成 128%（等于改了用户内容，
    复制出去的东西和别人看到的不一致）。
    """
    for text in ("样式表里写 line-height:165% 就够了。",
                 "改 `line-height:165%` 这一行，别动别的。"):
        html = asst_cards._workbench_html(text)
        assert '<body style="line-height:128%;">' in html, html[:400]
        assert "line-height:165%" in html, f"正文里的字面量被改写了：{text}"
    # 字号/字色之外的样式片段一律不碰：正文里出现 body 标签形状的文字也不算锚点
    literal = asst_cards._workbench_html('源码是 <body style="line-height:165%">')
    assert "line-height:165%" in literal, literal[:400]


def _document_blocks(html: str, font) -> list[tuple[str, float, float, int]]:
    """逐块量一份富文本：`(块文本, 块顶 y, 块内相邻两行的 y 差, 行数)`。

    不能用「`\\n` 连起来的 N 行」量行距：那在 Qt 里每行各成一块，块级比例只影响块内
    行距，块与块的间距与它无关（雅黑下恒为 24），两种比例量出来一模一样（旧守卫就是
    这么量的，23 与 29 都过）。块顶 y 走 `blockBoundingRect`（文档坐标），问"列表
    两项隔多远"才问得准。
    """
    from PySide6.QtGui import QTextDocument

    document = QTextDocument()
    document.setDocumentMargin(0)
    document.setDefaultFont(font)
    document.setTextWidth(700)
    document.setHtml(html)
    document.documentLayout().documentSize()   # 先结算一次排版，块的 lineAt 才有内容
    blocks = []
    block = document.firstBlock()
    while block.isValid():
        layout = block.layout()
        offsets = []
        for index in range(10):
            line = layout.lineAt(index)
            if not line.isValid():
                break
            offsets.append(line.y())
        pitch = (offsets[-1] - offsets[0]) / (len(offsets) - 1) if len(offsets) > 1 else 0.0
        top = document.documentLayout().blockBoundingRect(block).top()
        blocks.append((block.text(), top, pitch, len(offsets)))
        block = block.next()
    return blocks


def _body_line_pitch(html: str, font) -> tuple[float, int]:
    """第一段折行正文里相邻两行的 y 差（= 真行距）与行数。"""
    _text, _top, pitch, lines = _document_blocks(html, font)[0]
    return pitch, lines


#: 必然折成多行的一段正文（700px 列宽下两种平台都折成 4 行）。
_WRAPPED_PARA = (
    "这一段正文写得很长，是为了在固定宽度里折成好几行，从而量出真正的逐行行距。"
    "第二句继续往下写，保证第一行装不下它，于是排版器必须换行。"
    "第三句也写够长度，让整段至少占到三行以上，量出来的差值才有意义。"
    "第四句再加一些内容，免得在较窄的字体度量下只折成两行。"
    "第五句继续铺开，把这一段的长度推到四百个字附近，这样两种平台的字体度量"
    "都至少能折成三行，测量结果才稳定。"
)

#: 两个折行段落：**只有第一段**能拿到 body 那一份行高——这正是 P0-2 漏掉的情形
#: （同一段文字连发两遍，第一段 23.03px、第二段 18.0px）。
_TWO_WRAPPED_PARAS = _WRAPPED_PARA + "\n\n" + _WRAPPED_PARA
#: 列表之后的折行段落：列表项自带 style，它后面的段落同样拿不到 body 的比例。
_LIST_THEN_WRAPPED_PARA = "- 列表一\n- 列表二\n\n" + _WRAPPED_PARA


def _paragraph_pitches(html: str, font, count: int) -> list[tuple[float, int]]:
    """样本里每一段折行正文的 `(行距, 行数)`（按出现顺序，恰好 `count` 段）。"""
    blocks = [block for block in _document_blocks(html, font) if block[3] > 1]
    assert len(blocks) == count, blocks
    return [(pitch, lines) for _text, _top, pitch, lines in blocks]


@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_every_paragraph_gets_the_host_line_pitch():
    """P0-2：**每一段**折行正文的行距都是 23px±1，不只是第一段。

    旧实现只在 body 上换比例：真平台实测两段折行正文第一段 23.03、第二段 18.0
    （Qt 的块级行高只落到第一个块），同一段文字连发两遍，屏上却是两种行距。
    列表项不注入（P2 复审：注入后列表被撑松），所以列表那一档必须与正文区分得开。
    期望值由字体度量算出（off-screen 的字体度量不同：`lineSpacing()` 16 → 20.47px），
    真平台上再额外钉死绝对值 **23px ± 1**。反证半句同样重要：共享渲染器那一份 165%
    （实测 29.69px）必须明显更松——否则这条守卫分辨不出 23 与 29，等于没有守卫。
    """
    from PySide6.QtCore import Qt

    from pet.chat.markdown_view import markdown_to_html

    host = QLabel()
    host.setTextFormat(Qt.TextFormat.RichText)
    host.setWordWrap(True)
    host.setObjectName("assistant-bubble-body")
    host.setStyleSheet(theme.stylesheet(None))
    host.show()
    try:
        _pump()
        font = host.font()
        assert font.pixelSize() > 0, "QSS 的 14px 没落到正文上"
        spacing = QFontMetrics(font).lineSpacing()
        assert spacing > 0
        expected = spacing * 1.28
        for text, count in ((_TWO_WRAPPED_PARAS, 2), (_LIST_THEN_WRAPPED_PARA, 1)):
            html = asst_cards._workbench_html(text)
            pitches = _paragraph_pitches(html, font, count)
            for pitch, lines in pitches:
                assert abs(pitch - expected) <= 1.0, (text[:12], pitch, expected, spacing, lines)
                if app.platformName() == "windows":
                    assert abs(pitch - 23.0) <= 1.0, (text[:12], pitch, lines)
        # 列表项不是正文：它的行距必须与正文区分得开（被注入比例就会向正文靠拢）
        list_html = asst_cards._workbench_html(_LIST_THEN_WRAPPED_PARA)
        list_blocks = _document_blocks(list_html, font)
        list_tops = [top for body, top, _pitch, _lines in list_blocks if body.startswith("列表")]
        assert len(list_tops) == 2, list_blocks
        list_pitch = list_tops[1] - list_tops[0]
        assert abs(list_pitch - expected) > 1.0, (list_pitch, expected, list_blocks)
        if app.platformName() == "windows":
            assert abs(list_pitch - 23.0) > 1.0, list_pitch
        # 反证：165% 那一份（29.69px @ 雅黑）必须落在带外
        shared, _ = _body_line_pitch(markdown_to_html(_TWO_WRAPPED_PARAS), font)
        shared_paras = _paragraph_pitches(markdown_to_html(_TWO_WRAPPED_PARAS), font, 2)
        assert shared - min(pitch for pitch, _lines in shared_paras) > 1.0, (shared, shared_paras)
        # 屏上事实：QLabel 折 N 行的高度就是 N × 行距（±2px 取整）
        host.setText(asst_cards._workbench_html(_WRAPPED_PARA))
        _pump()
        pitch, lines = _body_line_pitch(asst_cards._workbench_html(_WRAPPED_PARA), font)
        assert abs(host.heightForWidth(700) - lines * pitch) <= 2.0, (
            host.heightForWidth(700), lines, pitch)
    finally:
        host.hide()
        host.deleteLater()


# ------------------------------------------- 3b. 动作段的斜体弱色（P2-8 同一个模式）
#: 一段多元素正文：标题、段落（加粗 / 斜体 / 行内代码 / 链接）、动作段、列表、围栏块。
_SNAPSHOT_SAMPLE = (
    "## 收口检查\n\n"
    "正文 **加粗**、*斜体*、`code` 与 [链接](https://x.org/a)。\n\n"
    "（笑了笑）继续。\n\n"
    "- 第一项\n- 第二项\n\n"
    "```\nprint(1)\n```\n"
)
_SHARED_BODY = '<body style="line-height:165%;">'
_HOST_BODY = '<body style="line-height:128%;">'
_ACTION_SPAN_OLD = f'<span style="{asst_cards._ACTION_STYLE}">'


def test_the_action_style_removal_leaves_the_body_text_alone():
    """P2-8 同模式：用户正文里写出动作段那串样式时，只许删**渲染器自己注入**的那一份。

    `markdown_view._restore_actions` 是这一串样式的唯一注入点，形态固定为
    `<span style="…">`；反过来，正文里写同一串时它会原样进 HTML（`<` 会被转义成 `&lt;`，
    所以正文永远造不出那个标签本身，造得出的是标签里那串字面量）——整份 `str.replace`
    会把用户内容删掉：旧实现下 `改 ``…`` 这一行。` 变成 `改  这一行。`，动作段里夹的
    那一段（`（见 ``…``）`）连代码内容一起被清空成 `<code …></code>`。
    """
    literal = asst_cards._ACTION_STYLE
    for text in (f"改 `{literal}` 这一行。", f"```\n{literal}\n```",
                 f"（见 `{literal}`）"):
        html = asst_cards._workbench_html(text)
        assert literal in html, f"正文里的字面量被删掉了：{text!r}\n{html}"


def test_the_action_segment_style_is_still_dropped():
    """正常动作段仍要丢掉斜体弱色（助手没有扮演场景），只是不许连正文一起删。

    普通文本里的同一串不需要锚点：那对括号被渲染器自己当成了动作段（`(128,…)`），
    只换掉那一层的样式，去掉标签之后正文一字不少。
    """
    html = asst_cards._workbench_html("（笑了笑）你好。")
    assert "font-style:italic" not in html, html
    assert "（笑了笑）" in html
    plain = asst_cards._workbench_html(f"样式表里写 {asst_cards._ACTION_STYLE} 就够了。")
    assert asst_cards._ACTION_STYLE in re.sub(r"<[^>]+>", "", plain), plain


def test_the_regular_body_rendering_is_byte_identical():
    """常规正文的渲染结果逐字节不变（标题 / 加粗 / 斜体 / 行内代码 / 链接 / 动作段 /
    列表 / 围栏块一片不落），换锚点不许顺手改排版。

    基准由共享渲染器**当场**产出的那一份构造，而不是冻结成 HTML 字面量：`toHtml()`
    会把当前默认字体的痕迹写进标记（有 `QApplication` 时块边距是 6px、行内代码带等宽族名，
    没有时是 0px 且不带），冻结下来会在别的字体/平台上假红。基准里只允许这三处差异：
    ① body 的行高只剩本宿主那一份；② 每一段正文各带一份宿主比例（P0-2：Qt 的块级
    行高只落到第一个块上，所以比例必须逐段写）；③ 动作段的包裹标签**只少那一条声明**
    （`<span style="">` 这串字节一个字都不许变，视觉等价但字节等价是这份判据的全部意义）。
    """
    from pet.chat.markdown_view import markdown_to_html

    raw = markdown_to_html(_SNAPSHOT_SAMPLE, link_color=theme.PRIMARY)
    assert raw.count(_SHARED_BODY) == 1, "共享渲染器没给 body 写 165%（基线变了）"
    assert raw.count(_ACTION_SPAN_OLD) == 1, "样本里要正好有一个动作段"
    assert len(re.findall(r'<p style="[^"]*">', raw)) >= 2, "样本要有多段正文"
    expected = (raw.replace(_SHARED_BODY, _HOST_BODY, 1)
                .replace(_ACTION_SPAN_OLD, '<span style="">')
                .replace('<p style="', '<p style="line-height:128%;'))
    assert asst_cards._workbench_html(_SNAPSHOT_SAMPLE) == expected


# ---------------------------------------------------------------- 4. 动作行
def test_the_copy_row_sits_below_the_body_on_hover():
    """复制在悬停/聚焦时出现；失败重试只由运行态行承载。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.finish("归档完了。")
        bubble.resize(700, 260)
        bubble.show()
        _pump()
        action_y = bubble.action_row.geometry().y()
        surface_height = bubble.surface.height()
        bubble.set_hovered(True)
        assert bubble.action_row.isHidden() is False, "悬停后出现"
        assert bubble.action_row.geometry().y() == action_y
        assert bubble.surface.height() == surface_height
        assert bubble.copy_button.isHidden() is False
        assert bubble.copy_button.graphicsEffect().opacity() == 1.0
        assert bubble.copy_button.text() == "复制"
        assert bubble.copy_button.accessibleName()
        assert bubble.retry_button.isHidden() is True, "成功的一轮没有重试"
        body_bottom = (bubble.body.mapTo(bubble.surface, QPoint(0, 0)).y()
                       + bubble.body.height())
        row_top = bubble.action_row.mapTo(bubble.surface, QPoint(0, 0)).y()
        assert row_top >= body_bottom, (row_top, body_bottom)
        assert bubble.action_row.height() == theme.ACTION_ROW_HEIGHT == 28
        assert bubble.surface.findChild(QWidget, "assistant-copy-detail") is None

        bubble.fail("HTTP 500")
        assert bubble.retry_button.isHidden() is False
        assert bubble.retry_button.property("tone") == "primary"
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_an_older_turn_reveals_its_actions_on_hover(tmp_path):
    """所有轮次保留动作槽；hover 只改变透明度且不推动下一条消息。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        for text in ("第一件事", "第二件事"):
            panel.set_input_text(text)
            panel.send_message()
            rid = service.sent[-1][2]
            service.started.emit(rid)
            service.delta.emit(rid, "做完了。")
            service.finished.emit(rid, "做完了。")
            _pump()
        first, last = panel._bubbles[0], panel._bubbles[-1]
        assert not last.action_row.isHidden(), "动作槽始终保留几何"
        assert not first.action_row.isHidden(), "旧轮次也保留动作槽几何"
        first_y = first.action_row.mapTo(panel.conversation_body, QPoint(0, 0)).y()
        next_y = last.mapTo(panel.conversation_body, QPoint(0, 0)).y()
        first.set_hovered(True)
        assert not first.action_row.isHidden()
        assert first.action_row.mapTo(panel.conversation_body, QPoint(0, 0)).y() == first_y
        assert last.mapTo(panel.conversation_body, QPoint(0, 0)).y() == next_y
        first.set_hovered(False)
        assert not first.action_row.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def test_the_more_menu_is_a_vector_icon_available_on_hover_with_steps():
    """有无步骤都不生成旧卡头或裸省略号，悬停也不会恢复。"""
    with_steps = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "做完了。")
    try:
        with_steps.add_step("📁 看完目录 下载（42 项）")
        with_steps.finish("做完了。")
        for hovered in (False, True):
            with_steps.set_hovered(hovered)
            assert with_steps.steps.toggle.isHidden() is False
            assert with_steps.head is None
            assert with_steps.menu_button is None
            assert with_steps.findChild(QWidget, "assistant-bubble-head") is None
    finally:
        with_steps.deleteLater()

    without_steps = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        without_steps.finish("做完了。")
        without_steps.set_hovered(True)
        assert without_steps.menu_button is None
        assert without_steps.head is None
        assert without_steps.findChild(QWidget, "assistant-bubble-head") is None
    finally:
        without_steps.deleteLater()


def test_the_more_menu_does_not_drift_with_the_body_width():
    """有步骤时，短正文和长正文的两种固定宽度都不生成旧卡头或裸省略号。"""
    for text, width in (("短一句。", 360), ("这一句要长得多，" * 12, 620)):
        bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, text)
        try:
            bubble.setStyleSheet(theme.stylesheet(None))
            bubble.add_step("📁 看完目录 下载（42 项）")
            bubble.finish(text)
            bubble.apply_available_width(700)
            bubble.surface.setFixedWidth(width)
            bubble.resize(720, 400)
            bubble.show()
            _pump()
            assert bubble.surface.width() == width, "宽度是测试给的，不是平台量出来的"
            assert bubble.steps.toggle.isVisible()
            assert bubble.head is None
            assert bubble.menu_button is None
            assert bubble.findChild(QWidget, "assistant-bubble-head") is None
        finally:
            bubble.hide()
            bubble.deleteLater()


# ---------------------------------------------------------------- 5. 头像与首行
def test_a_turn_without_steps_keeps_the_body_below_the_turn_header():
    """回合头承担身份与动作，正文从回合头之后开始，不再回到头像中线对齐。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "第一行\n第二行")
    try:
        bubble.setStyleSheet(theme.stylesheet(None))
        bubble.finish("第一行\n第二行")
        assert bubble.head is None
        assert bubble.menu_button is None
        assert bubble.findChild(QWidget, "assistant-bubble-head") is None
        bubble.resize(700, 220)
        bubble.show()
        _pump()
        spacing = QFontMetrics(bubble.body.font()).lineSpacing()
        assert spacing > 0
        first_centre = bubble.body.mapTo(bubble, QPoint(0, 0)).y() + spacing / 2
        header_bottom = (bubble.turn_header.mapTo(bubble, QPoint(0, 0)).y()
                         + bubble.turn_header.height())
        assert first_centre > header_bottom, (first_centre, header_bottom)
        assert bubble.avatar.mapTo(bubble, QPoint(0, 0)).y() < header_bottom
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 6. 失败只说一次
def test_a_failed_turn_says_it_once_and_keeps_the_raw_error_in_the_details():
    """短原因只显示一次；原始错误在下方详情中默认展开且保留全文。"""
    raw = "OpenAIError: HTTP 500 upstream connect error (traceback attached)"
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.fail(raw)
        visible = _shown_texts(bubble)
        assert raw not in visible
        assert not bubble.details_expanded()
        assert bubble.detail_text() == raw
        bubble.detail_toggle.click()
        visible = _shown_texts(bubble)
        assert visible.count(raw) == 1, visible
        headline = asst_cards.failure_headline(raw)
        assert visible.count(headline) == 1, visible
        assert bubble.conclusion() == headline, "结论这份数据仍在（复制/落盘要它）"
    finally:
        bubble.deleteLater()


# ---------------------------------------------------------------- 6b. 窗口未声明要自己说话
def test_an_undeclared_context_window_says_so_and_never_blames_the_network():
    """L8：模型的窗口/输出上限没有任何来源声明时，结论要自己点出这件事。

    真实链路（主控逐跳核过）：`crates/pet-providers/src/limits.rs` 的 `UndeclaredLimits`
    → RPC 错误原文 → `harness_lane._fail("Harness 这一轮没能开始：{exc}")`
    → `AssistantBubble.fail` → `failure_headline`。原文是英文长句（含 --context-window
    与 GET /models），过去落到兜底「这一轮没做成」，用户既不知道为什么、也找不到下一步。
    """
    raw = (
        'Harness 这一轮没能开始：the limits of model "stub" are not declared '
        "(contextWindow and maxOutputTokens). A context window is a fact about the model, "
        "not a default, so this run is refused instead of guessing one. Declare it with "
        "`--context-window <tokens> --max-output-tokens <tokens>`, add the model to the "
        "product model config passed with `--model-config <file>`, or point the run at an "
        "endpoint whose GET /models lists them"
    )
    headline = asst_cards.failure_headline(raw)
    assert "窗口" in headline or "上限" in headline, headline
    assert "网络" not in headline, "配置缺失不许说成网络故障"
    assert headline != "这一轮没做成。", "不许落到兜底：用户看不出下一步"


def test_a_real_connection_failure_is_still_a_network_one():
    """反方向：真的连不上照旧归网络——新分类不许把这一类也吃掉。"""
    headline = asst_cards.failure_headline(
        "Harness 这一轮没能开始：connect to 127.0.0.1:8641 failed: connection refused")
    assert "网络" in headline, headline


# ---------------------------------------------------------------- 7. 空态能力事实
def test_no_model_means_one_connect_row_and_no_promise(tmp_path):
    """P1：没连模型时只留一行「先连上一个模型」，不再写「说一句就好」。"""
    config = Config(base=tmp_path)
    _without_model(config)
    rows = asst_cards.empty_intents(config)
    assert [row[0] for row in rows] == [asst_cards.EMPTY_INTENT_CONNECT_MODEL[0]]
    assert "说一句" not in asst_cards.empty_hint(config)


def test_a_configured_model_offers_a_small_set_of_real_work(tmp_path):
    """配好模型后提供少量真实工作入口，仍不变成营销卡片阵。"""
    config = Config(base=tmp_path)
    assert "说一句就好" in asst_cards.empty_hint(config)
    assert len(asst_cards.empty_intents(config)) >= 2


def test_the_connect_row_opens_the_connection_form_and_never_fills_the_composer(tmp_path, monkeypatch):
    """点「先连上一个模型」的落点是**填连接的那张表单**，不是输入框。

    2026-11-17 重钉（两次）：先是"设置搬进了独立的「AI 与助手」窗口"，同日 W63 又搬回
    **面板这一页**（用户红线：不许再额外弹窗）——六页成了 `PAGE_SETTINGS` 左列的六类。
    所以落点重新是 `current_page() == PAGE_SETTINGS` **加上**"当前分类是「模型与连接」"；
    并且**一个窗口都不许开**（`open_window` 被调就是这条红）。另加老那条：
    "输入框里没有多出那句话"——旧实现退回填字就是这条红。
    """
    from pet.assistant import ai_settings_entry as entry_mod
    from pet.assistant import settings_host as host_mod

    opened = []
    monkeypatch.setattr(entry_mod, "open_window",
                        lambda owner, **kwargs: opened.append(owner))

    panel, _service, config = _panel(tmp_path)
    try:
        _without_model(config)
        panel.refresh_status()
        _pump()
        state = panel.empty_state
        assert [row.title() for row in state.suggestions] == [
            asst_cards.EMPTY_INTENT_CONNECT_MODEL[0]]
        assert state.hint.isHidden() is True, "没连模型时不摆那句承诺"
        state.suggestions[0].click()
        _pump()
        assert panel.current_page() == "settings", "点它必须落到设置页"
        assert panel.settings_host.current_category() == host_mod.CATEGORY_MODELS, (
            panel.settings_host.current_category())
        assert opened == [], f"这条路仍然开了独立窗口：{opened}"
        assert panel.input.toPlainText() == "", "这一行不是「填进输入框」，不许把标题写进去"
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def test_no_model_makes_the_greeting_and_the_composer_tell_the_truth(tmp_path):
    """P2：没连模型时标题不再问「要我做点什么？」，输入区也不装作能发。

    第三轮复审的三处说法互相矛盾：标题在邀请、输入框能打字、发送键能按——而此刻一步也
    做不成。真能用的一步只有"去填一次模型"（那行建议本来就在），所以标题写事实、输入区
    禁用并说明。反方向守住"不许变成常显"：模型一配回来，标题与输入区照旧。
    """
    from pet.assistant import chrome as asst_chrome

    panel, _service, config = _panel(tmp_path)
    try:
        _without_model(config)
        panel.refresh_status()
        _pump()
        assert panel.empty_state.title.text() == asst_chrome.MODEL_MISSING_TITLE
        assert panel.empty_state.title.text() != asst_cards.EMPTY_TITLE, (
            "没连模型时标题不许再问「要我做点什么？」")
        assert panel.input.isEnabled() is False, "这一步发不出去，输入框不许装作能用"
        assert panel.send_enabled() is False
        assert panel.input.placeholderText() == asst_chrome.MODEL_MISSING_PLACEHOLDER
        assert "模型" in panel.input.toolTip(), panel.input.toolTip()

        _with_model(config)
        panel.refresh_status()
        _pump()
        assert panel.empty_state.title.text() == asst_cards.EMPTY_TITLE
        assert panel.input.isEnabled() is True
        assert panel.input.placeholderText() == asst_cards.COMPOSER_IDLE_HINT
        assert panel.send_enabled() is False, "配好了但还没写字：本来就不该能发"
        panel.set_input_text("帮我整理下载")
        _pump()
        assert panel.send_enabled() is True, "配好模型之后发送键照旧回来"
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def test_the_connect_row_in_a_bare_host_uses_the_parent_chain_entry(monkeypatch):
    """没有面板时也走同一条父链：第一个能开门的主机就是落点。

    2026-11-17 重钉（W63）：落点回到"面板自己那一页"——父链认出第一个实现
    `open_settings` 的主机，然后让它把**同一页**切到「模型与连接」分类
    （`host.settings_host.open_category()`）。一个独立窗口都不开。
    """
    from pet.assistant import ai_settings_entry as entry_mod

    opened = []
    monkeypatch.setattr(entry_mod, "open_window",
                        lambda owner, **kwargs: opened.append(owner))

    class _Host(QWidget):
        def open_settings(self):  # noqa: D401 - 父链的身份标记
            self.settings_calls = getattr(self, "settings_calls", 0) + 1
            self.settings_host = self

        def open_category(self, key=None):
            self.category = key

    host = _Host()
    state = asst_cards.AssistantEmptyState(parent=host)
    try:
        state.apply_capabilities(_NoModelConfig())
        assert len(state.suggestions) == 1
        state.suggestions[0].click()
        assert getattr(host, "settings_calls", 0) == 1, "父链上第一个面板必须被打开"
        assert opened == [], f"这条路仍然开了独立窗口：{opened}"
    finally:
        state.deleteLater()
        host.deleteLater()
        _pump()


class _NoModelConfig:
    """最小的"没连模型"配置面（只答空态读到的那两项事实）。"""

    def get(self, key, default=None):
        return default

    def chat_settings(self):
        from pet.chat.models import ChatSettings

        return ChatSettings.from_dict(
            {"providers": {"openai-main": {"model": "", "base_url": ""}}})


def test_the_model_fact_touches_no_credential_and_no_socket(tmp_path, monkeypatch):
    """P1 的硬边界：判定不许读钥匙串、不许联网（两条都在这里放炸弹）。"""
    from pet.chat import models as chat_models

    def boom(*args, **kwargs):
        raise AssertionError("空态判定不许联网 / 读凭据")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(http_util, "dial", boom)   # 模型主链路的唯一连接出口
    monkeypatch.setattr(chat_models.SecretStore, "get", boom)
    monkeypatch.setattr(Config, "resolve_api_key", boom)
    config = Config(base=tmp_path)
    # 配好的模型：真实文字/代码入口不需要联网或读取凭据就能填进输入框。
    assert len(asst_cards.empty_intents(config)) >= 2
    assert asst_cards.empty_hint(config)
    _without_model(config)
    assert [row[0] for row in asst_cards.empty_intents(config)] == [
        asst_cards.EMPTY_INTENT_CONNECT_MODEL[0]]
    assert asst_cards.empty_hint(config) is not None


# ---------------------------------------------------------------- 8. 建议行
def test_the_empty_state_suggestion_column_is_capped_at_960():
    assert asst_cards.SUGGESTION_COLUMN_WIDTH == 960


def test_the_suggestion_tail_follows_its_text(tmp_path):
    """P1：尾部是一枚 **12px 带杆箭头**，紧跟在说明文字的右边缘，不被 stretch 推远。

    历史（两次都改的是同一个格子）：W66-B3（2026-11-18）先把 `Chevron` 换成「试试」
    文字标签；2026-11-21 静态视觉批又换回箭头——四条建议各写一遍「试试」读起来像模板，
    箭头只说"进这一条"。所以这条按**现在**的设计读四件事，比旧版只强不弱：

    1. **形状**：尾部是 `chrome.Chevron`，带杆、朝右、12px（形状即语义：带杆=往那边走，
       折角=可以展开）；行里恰好只有这一枚，不是"多插了一个还能过"；
    2. **旧设计清干净**：这一行里读不到「试试」这类重复词（不是藏在控件里）；
    3. **跟随关系**：箭头左边缘贴着**说明文字量出来的**右边缘（0..16px）；
    4. **行变宽也不跟着行右缘漂**：把行拉宽 200px，这个间距不变、右侧余量长大。
       旧实现把尾巴交给整行右缘，行一变宽箭头就漂到 280px 外——"跟随"是相对文字的。

    2026-11-24：空态默认不摆建议阵（§3.5），所以这里用**注入**的那一行量（组件本身
    还在用：模型没连上时那条「先连上一个模型」就是它的同一个控件）。
    """
    state = asst_cards.AssistantEmptyState(
        intents=asst_cards.EMPTY_INTENTS[:1], config=Config(base=tmp_path))
    try:
        state.resize(760, 420)
        state.show()
        _pump()
        row = state.suggestions[0]
        chevrons = row.findChildren(Chevron)
        assert chevrons == [row.chevron], "尾部应当恰好是一枚 Chevron"
        assert row.chevron.is_stem(), "建议行尾部是带杆箭头，不是可展开的折角"
        assert row.chevron.angle() == 0, "箭头朝右（进这一条）"
        assert (row.chevron.width(), row.chevron.height()) == (12, 12), (
            row.chevron.width(), row.chevron.height())
        assert "试试" not in " ".join(label.text() for label in row.findChildren(QLabel)), (
            "「试试」是旧设计，箭头取代它之后不该还在行里")

        def gap_to_text() -> tuple[int, int]:
            # 量的是**文字的右边缘**，不是 label 控件的右边缘：旧实现在 label 上撑了
            # 一整格，控件右边贴着箭头，屏上文字与箭头之间其实隔了 280px。
            left = row.detail_label.mapTo(row, QPoint(0, 0)).x()
            text_right = left + QFontMetrics(
                row.detail_label.font()).horizontalAdvance(row.detail_label.text())
            tail_left = row.chevron.mapTo(row, QPoint(0, 0)).x()
            return tail_left - text_right, row.width() - (tail_left + row.chevron.width())

        gap, slack = gap_to_text()
        assert 0 <= gap <= 40, (gap, slack)

        # 行变宽：间距不变、右侧余量接走多出来的宽度（弹性在箭头**之后**）
        before_width = row.width()
        row.setFixedWidth(before_width + 200)
        _pump()
        gap_after, slack_after = gap_to_text()
        assert row.width() == before_width + 200, (row.width(), before_width)
        assert 0 <= gap_after <= 40, (gap_after, gap, "行变宽后箭头离开了文字")
        assert slack_after >= slack + 190, (slack_after, slack)
    finally:
        state.hide()
        state.deleteLater()
        _pump()


def test_a_suggestion_row_measures_its_own_height_instead_of_fixing_it():
    """P1：去掉 setWordWrap(False) 与固定 38px 高度，行高按字体度量算（折行就变高）。"""
    long_copy = (("把下载文件夹里的截图全部按类型归档并重命名",
                  "按类型归档截图、安装包与文档，重名的自动加序号，原件留在原处", "file"),)
    state = asst_cards.AssistantEmptyState(intents=long_copy)
    try:
        state.setFixedWidth(320)
        state.show()
        _pump()
        row = state.suggestions[0]
        assert row.title_label.wordWrap() is True
        assert row.detail_label.wordWrap() is True
        # 高度按行自己的真实列宽量；长文案在窄窗必须长高，短文案保持单行。
        measured = row.heightForWidth(row.width())
        assert measured > asst_cards.SUGGESTION_ROW_HEIGHT, measured
        assert row.width() > 0
        # 空态把**量出来的**高度写到行上（`_sync_row_heights`），不是写死的 38
        assert row.minimumHeight() == measured, (row.minimumHeight(), measured)
    finally:
        state.hide()
        state.deleteLater()
        _pump()


@pytest.mark.parametrize("width,height", ((940, 680), (860, 580)))
def test_the_short_suggestions_stay_compact(tmp_path, width, height):
    """反方向：短中文建议行仍是紧凑的一行（38px 当地板，不被撑高）。"""
    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(width, height)
        panel.show()
        _pump()
        for row in panel.empty_state.suggestions:
            assert row.height() == asst_cards.SUGGESTION_ROW_HEIGHT, row.height()
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


# ---------------------------------------------------------------- 9. 任务记录合计
def test_the_total_duration_says_it_also_covers_the_steps_the_row_hides():
    """P2：右列写「9.1 秒」、行内只写得清 8.2 秒——差额是行内不写的短步骤，要说清。

    口径不变（一秒以内的步骤仍不占字，毫秒数是开发者读数；合计仍照实算总和），补的是
    "差额有解释"：合计那一格的悬停里写明它含几步不到 1 秒。
    """
    from datetime import datetime

    from pet.assistant import task_log as task_log_mod
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    task = TimelineTask(
        kind="turn", started=datetime.now().astimezone(), title="整理下载",
        tools=(
            TimelineTool(name="fs_read", ok=True, duration_ms=4200.0),
            TimelineTool(name="fs_write", ok=True, duration_ms=4000.0),
            TimelineTool(name="fs_write", ok=True, duration_ms=900.0),
        ),
        total_ms=9100.0)
    row = task_log_mod._TaskRow(task)
    try:
        detail = row.detail_label.text()
        assert "4.2 秒" in detail and "4.0 秒" in detail, detail
        assert "900" not in detail and "0.9" not in detail, f"短步骤仍不上屏：{detail}"
        assert row.duration_label.text() == "9.1 秒", row.duration_label.text()
        tip = row.duration_label.toolTip()
        assert "9.1 秒" in tip, tip
        assert "1 步不到 1 秒" in tip, f"合计比行内多出来的那一步要说清：{tip}"
    finally:
        row.deleteLater()


def test_a_total_that_the_row_can_reconcile_gets_no_extra_explanation():
    """反方向：每一步都 ≥1 秒时，合计与行内加得起来，悬停里不许再多一句废话。"""
    from datetime import datetime

    from pet.assistant import task_log as task_log_mod
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    task = TimelineTask(
        kind="turn", started=datetime.now().astimezone(), title="整理下载",
        tools=(
            TimelineTool(name="fs_read", ok=True, duration_ms=4200.0),
            TimelineTool(name="fs_write", ok=True, duration_ms=4000.0),
        ),
        total_ms=8200.0)
    row = task_log_mod._TaskRow(task)
    try:
        assert row.duration_label.text() == "8.2 秒", row.duration_label.text()
        tip = row.duration_label.toolTip()
        assert "8.2 秒" in tip, tip
        assert "不到 1 秒" not in tip, tip
    finally:
        row.deleteLater()


# ---------------------------- 9. 第二轮专项复审（P0-2 的邻居 + P1-3 / P2 四条）
def test_the_copy_row_stays_out_of_a_streaming_turn():
    """P2：流还没结束就不给「复制」——否则用户复制到的是半截回答。

    面板每追加一次正文都会走 `apply_available_width` 这条既有入口（`_sync_action_row`
    就在它上面重算），所以这里照同一条路径验证：流式态下整行不出现，终态才给。
    """
    from PySide6.QtCore import Qt

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.append_text("第一段写了一半。")
        bubble.set_state(asst_cards.STATE_STREAMING)
        bubble.apply_available_width(700)
        assert bubble.copy_target().strip(), "原文本来就在（这只是数据侧，不是入口）"
        assert not bubble.action_row.isHidden(), "流式期间也保留动作槽几何"
        assert bubble.copy_button.graphicsEffect().opacity() == 0
        assert bubble.copy_button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bubble.finish("第一段写完了。")
        assert not bubble.action_row.isHidden(), "终态静息保留动作槽但隐藏按钮"
        bubble.set_hovered(True)
        assert bubble.action_row.isHidden() is False
        assert bubble.copy_button.graphicsEffect().opacity() == 1.0
        assert not bubble.copy_button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    finally:
        bubble.deleteLater()


def test_the_copy_button_hugs_the_body_left_edge():
    """P2：「复制」不再比正文多缩进约 10px（第一个按钮的左内边距 0，底色只在右侧包住文字）。

    量的是**画出来的图标左缘**：按钮控件的左缘本来就与正文左缘同一条线，`padding` 只把
    图标往里推。旧 QSS `padding: 0 8px` ⇒ 图标落在正文右侧 10px（1 边框 + 8 内边距 +
    抗锯齿）；`padding: 0 8px 0 0` ⇒ 2px。右侧那 8px 留着（hover 底色仍然只向右收）。
    """
    from PySide6.QtGui import QColor

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "归档完了。")
    try:
        bubble.setStyleSheet(theme.stylesheet(None))
        bubble.finish("归档完了。")
        bubble.resize(700, 260)
        bubble.show()
        _pump()
        bubble.set_hovered(True)
        _pump()
        assert bubble.copy_button.graphicsEffect().opacity() == 1.0
        button = bubble.copy_button
        image = button.grab().toImage()
        ink = QColor(theme.INK_MUTED).getRgb()[:3]
        icon_columns = [x for x in range(image.width()) for y in range(image.height())
                        if image.pixelColor(x, y).alpha() > 60
                        and all(abs(a - b) <= 8
                                for a, b in zip(image.pixelColor(x, y).getRgb()[:3], ink))]
        assert icon_columns, "图标没画出来（探针失效，不是产品结论）"
        body_left = bubble.body.mapTo(bubble.surface, QPoint(0, 0)).x()
        button_left = button.mapTo(bubble.surface, QPoint(0, 0)).x()
        offset = min(icon_columns) + button_left - body_left
        assert offset <= 3, (offset, button_left, body_left)
    finally:
        bubble.hide()
        bubble.deleteLater()
        _pump()
    rule = re.search(r"QPushButton#assistant-turn-action \{[^}]*\}", theme.stylesheet(None))
    assert rule is not None, "QSS 里没有这一档动作行样式"
    assert "padding: 0 8px 0 0;" in rule.group(0), rule.group(0)


def test_a_step_left_running_when_the_turn_ends_says_it_did_not_finish():
    """P2：终态时残留的「正在…」要改成完成时的实话（节点已经变灰，文字不能还是进行时）。

    数据侧照旧：`lines()` 保留播报原文（落盘、复制详情、结果配对都读它）。
    """
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("⏰ 正在建提醒：周五 20:50 抢票")
        assert "正在建提醒" in _shown_texts(bubble), "还在跑的一轮照旧是进行时"
        bubble.fail("HTTP 500")
        shown = _shown_texts(bubble)
        assert "正在建提醒" not in shown, shown
        assert "没做完：建提醒" in shown, shown
        assert bubble.steps.lines()[0] == "⏰ 正在建提醒：周五 20:50 抢票", "原文一个字不许改"
    finally:
        bubble.deleteLater()


def test_the_card_menu_appears_on_hover_with_the_step_summary():
    """步骤摘要常显；流式、悬停和完成后都不生成旧卡头或裸省略号。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("⏰ 正在建提醒：周五 20:50 抢票")
        bubble.set_state(asst_cards.STATE_STREAMING)
        assert bubble.steps.toggle.isHidden() is False, "摘要必须常显"
        assert bubble.menu_button is None
        assert bubble.head is None
        assert bubble.findChild(QWidget, "assistant-bubble-head") is None
        bubble.set_hovered(True)
        assert bubble.menu_button is None
        assert bubble.head is None
        assert bubble.findChild(QWidget, "assistant-bubble-head") is None
        bubble.finish("好。")
        assert bubble.steps.toggle.isHidden() is False
        assert bubble.menu_button is None
        assert bubble.head is None
        assert bubble.findChild(QWidget, "assistant-bubble-head") is None
    finally:
        bubble.deleteLater()


def test_a_busy_composer_says_where_the_next_sentence_goes(tmp_path):
    """P1-3 / W9-UX §4：执行中 placeholder 说明**这句话会去哪**；停止入口只剩输入区那一个。

    2026-11-15：忙时按 Enter 的默认动作改成**排队**，所以那句话从"补充一句"改成
    "排队：这一轮结束后自动发出（Ctrl+Enter 插话）"——两条路（排队 / 插话）都要在
    一句话里说清，否则用户不知道默认动作是什么。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        # 2026-11-25：Ctrl+Enter 的说明已在发送键 tooltip 里，占位符只留排队语义。
        assert asst_cards.COMPOSER_BUSY_HINT == "排队：这一轮结束后自动发出"
        assert "排队" in asst_cards.COMPOSER_BUSY_HINT
        # 反向断言：快捷键说明**不许**回到这一格（它在发送键 tooltip 里）。
        assert "Ctrl+Enter" not in asst_cards.COMPOSER_BUSY_HINT
        assert panel.input.placeholderText() == asst_cards.COMPOSER_IDLE_HINT
        panel.set_input_text("帮我建个提醒")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        _pump()
        assert panel.input.placeholderText() == asst_cards.COMPOSER_BUSY_HINT
        assert panel.stop_button.isHidden() is False, "执行中的停止键在输入区"
        assert not panel._bubbles[-1].findChildren(QWidget, "assistant-step-cancel")
        service.finished.emit(rid, "好了。")
        _pump()
        assert panel.input.placeholderText() == asst_cards.COMPOSER_IDLE_HINT
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


# ---------------------------------------------- 7. 失败原因是一条行内文字，不是输入框
def test_the_failed_reason_has_no_box_around_it():
    """失败原因去掉通栏描边盒：12–13px 次级墨色行内文字，与"停下"那一态一致。

    改前 `QFrame#assistant-bubble[state="failed"] QLabel#assistant-detail` 给了
    `background: SURFACE` + `1px BORDER` + `padding: 8px 10px`：一整条 715px 的通栏色块，
    读起来像输入框，也和"整页只有一个带底+圆角的元素（用户气泡）"这条判据冲突
    （ops5.5 复核 ⑤）。
    """
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    rule = table['QFrame#assistant-bubble[role="assistant"][state="failed"] '
                'QLabel#assistant-detail']
    assert rule.get("background", "transparent").lower() in ("transparent", "none"), rule
    assert rule.get("border", "none").lower() in ("none", "0", ""), rule
    assert float(rule.get("padding", "0").split()[0].removesuffix("px")) == 0, rule
    assert rule["color"].upper() == theme.INK_MUTED.upper(), rule
    assert 12 <= int(rule.get("font-size", "12").removesuffix("px")) <= 13, rule


def test_the_failed_reason_still_reads_and_wraps_at_a_narrow_width():
    """去盒之后原因照样读得出来：全文在、允许折行、窄宽不会被裁，结论仍是失败色。"""
    raw = ("读取项目笔记时遇到一个可恢复的问题：文件正被另一个程序占用，"
           "已经重试了两次，第三次仍然没有拿到读锁。")
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.resize(420, 360)
        bubble.show()
        bubble.fail(raw)
        _pump()
        assert bubble.detail_label.text() == raw, bubble.detail_label.text()
        assert bubble.detail_label.wordWrap() is True
        assert not bubble.detail_label.isVisibleTo(bubble)
        bubble.detail_toggle.click()
        _pump()
        assert bubble.detail_label.isVisibleTo(bubble)
        metrics = QFontMetrics(bubble.detail_label.font())
        assert metrics.horizontalAdvance(bubble.detail_label.text()) > bubble.detail_label.width(), (
            "这一条没到折行的长度，用例外层就没被验到")
        assert bubble.detail_label.height() >= metrics.lineSpacing() * 2, (
            "窄宽下没有折行", bubble.detail_label.height(), metrics.lineSpacing())
        assert bubble.detail_label.width() <= bubble.width(), (
            bubble.detail_label.width(), bubble.width())
        # 结论那一行仍然是失败色（红），不跟着去盒一起变灰
        from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

        table = {}
        for selector, decls in _blocks(_rendered_sheet()):
            table.setdefault(selector, {}).update(decls)
        conclusion = table['QFrame#assistant-bubble[role="assistant"][state="failed"] '
                             'QLabel#assistant-conclusion']
        assert conclusion["color"].upper() == theme.FAIL_TEXT.upper(), conclusion
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- 10. 工具行栅格
def _tool_bubble(*rows):
    """一格助手消息 + 若干工具行（`(tool_name, summary)`），展开好并跑完一拍。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "读完了。")
    bubble.setStyleSheet(theme.stylesheet(None))
    for index, (tool_name, summary) in enumerate(rows):
        bubble.upsert_tool({
            "operation_id": f"op{index}", "turn_id": "turn:1", "tool_name": tool_name,
            "state": "committed", "outcome": "succeeded",
            "text": f"读取 项目笔记{index}.md", "summary": summary,
        })
    bubble.steps.expand()
    bubble.resize(700, 320)
    bubble.show()
    _pump()
    return bubble


def test_the_tool_row_keeps_the_upstream_gutter_gap_and_indent():
    """工具行照上游 2.6.0 的变量表排版：图标槽 20、间隙 8、文字从 28 起。

    改前图标本身就是"格子"（13px），文字实际只缩进 13；认不出工具的行更从 0 起排——
    同一块里于是有两条文字轴。这里按上游 `--tl-gutter / --tl-gap / --tl-indent` 钉住：
    槽是 20 的方格（图标在格里居中）、文字从 28 起、**有没有图标都一样**。
    """
    bubble = _tool_bubble(("fs.read", ""), ("fs.date", ""))     # 第二个工具认不出 → 无图标
    try:
        rows = bubble.steps._rows
        assert len(rows) == 2, rows
        icon = rows[0].findChild(QLabel, "assistant-step-tool-icon")
        assert icon is not None, "读文件那一行没有图标"
        assert icon.width() == asst_cards.STEP_ICON_SLOT == 20, icon.width()
        assert icon.pixmap().width() < icon.width(), "图标没有落在槽里（贴边画满了 20）"
        assert rows[1].findChild(QLabel, "assistant-step-tool-icon") is None, (
            "认不出的工具仍画了节点图标")
        for row in rows:
            text = row.findChild(QLabel, "assistant-step-text")
            assert text.mapTo(row, QPoint(0, 0)).x() >= asst_cards.STEP_TEXT_INDENT
    finally:
        bubble.hide()
        bubble.deleteLater()
        _pump()


def test_the_expanded_output_indents_to_the_text_column():
    """展开区缩进 28（= 图标槽 + 间隙），与这一行的文字同列，不再另起一条竖轴。

    改前 `InlineDetails` 自带 24 的左边距：文字在 13、展开的日志在 24，一列里两条轴。
    """
    from PySide6.QtWidgets import QToolButton

    bubble = _tool_bubble(("fs.read", "第一行\n第二行\n第三行\n第四行"))
    try:
        row = bubble.steps._rows[0]
        more = row.findChild(QToolButton, "assistant-step-output")
        assert more is not None, "有输出的行没有「读完整输出」入口"
        more.click()
        _pump()
        text = row.findChild(QLabel, "assistant-step-text")
        log = row.findChild(QWidget, "assistant-inline-log")
        assert log is not None and not log.isHidden(), "点了没展开"
        assert log.mapTo(row, QPoint(0, 0)).x() >= asst_cards.STEP_TEXT_INDENT
        assert text.mapTo(row, QPoint(0, 0)).x() == log.mapTo(row, QPoint(0, 0)).x()
    finally:
        bubble.hide()
        bubble.deleteLater()
        _pump()


# ---------------------------------------------------------------- 11. 卡片右轴
def test_every_tail_element_lands_on_one_right_axis():
    """状态图形与折角收在同一条右轴（卡片右缘 − `MESSAGE_PAD_X`）。

    用户实测过六个右缘：状态图形、动作箭头、折角各在自己的位置上。现在状态图形是行尾
    那一格（`assistant-step-tail`）的**最后一个**成员，动作只往左长——加不加动作都不许
    把它推离那条线；步骤条的折角用同一个常量，落在同一个 x。
    """
    from pet.assistant.status_glyph import StatusGlyph

    bubble = _tool_bubble(("fs.read", "有输出的一行"), ("fs.date", ""), ("fs.write", ""))
    try:
        surface = bubble.surface
        bar_right = (bubble.steps.mapTo(surface, QPoint(0, 0)).x() + bubble.steps.width()
                     - bubble.steps._layout.contentsMargins().right())
        axis = bar_right - asst_cards.MESSAGE_PAD_X
        rights = []
        for row in bubble.steps._rows:
            tail = row.findChild(QWidget, "assistant-step-tail")
            glyph = row.findChild(StatusGlyph)
            assert tail is not None and glyph is not None
            right = glyph.mapTo(surface, QPoint(0, 0)).x() + glyph.width()
            rights.append(right)
            assert tail.mapTo(surface, QPoint(0, 0)).x() + tail.width() == bar_right
        assert set(rights) == {axis}, (rights, axis, "行尾状态没有落同一条轴上")
        fold = bubble.steps.toggle_arrow
        fold_right = fold.mapTo(surface, QPoint(0, 0)).x() + fold.width()
        assert fold_right == axis, (fold_right, axis, "折角不在右轴上")
    finally:
        bubble.hide()
        bubble.deleteLater()
        _pump()


# ---------------------------------------------------------------- 12. 空态居中
def test_the_welcome_block_is_centered_by_its_text_column(tmp_path):
    """空态的居中对象是**看得见的那一块**，不是比它宽的框。

    纵向：上下弹性 + 上下同一条内距（改前 92 / 48，弹性再等分也把块压低了 22px）。
    横向：块的宽度就是"图形栏 + 间隙 + 文字列"，建议行被夹在列内折行——改前一条长建议
    能把块撑宽 60px，而头像与文字留在左边，看得见的那一列于是比列中心偏左。
    """
    long_copy = (("把下载文件夹里的截图全部按类型归档并重命名",
                  "按类型归档截图、安装包与文档，重名的自动加序号，原件留在原处", "file"),)
    for intents in (None, long_copy):
        state = asst_cards.AssistantEmptyState(intents=intents, config=None)
        try:
            state.resize(940, 640)
            state.show()
            _pump()
            holder = state._holder
            margins = state.layout().contentsMargins()
            assert margins.top() == margins.bottom(), (
                "上下内距不一致时弹性居中不了", margins)
            center = holder.mapTo(state, QPoint(0, 0)).y() + holder.height() / 2
            assert abs(center - state.height() / 2) <= 1, (center, state.height())
            available = state.width() - margins.left() - margins.right()
            need = min(asst_cards.SUGGESTION_COLUMN_WIDTH, available)
            assert holder.width() == need, (holder.width(), need, "工作列宽度不随装饰或长文案漂移")
            left = holder.mapTo(state, QPoint(0, 0)).x()
            assert abs((left - margins.left())
                       - (state.width() - margins.right() - left - holder.width())) <= 1, (
                "文字列没有居中", left, holder.width(), state.width())
        finally:
            state.hide()
            state.deleteLater()
            _pump()
