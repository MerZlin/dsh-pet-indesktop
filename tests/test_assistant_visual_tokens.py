# -*- coding: utf-8 -*-
"""助手面板的视觉令牌与版式判据（设计规格 2026-10-26 §7.3）。

本文件只钉**能机器判的**那几条，不评价好看不好看：

1. 渲染后的样式表里每个色值都在规格 §1.1 的色板里；
2. 所有 `font-size` ≥ 12（中文最小字号是硬线）；
3. 文字对底色的对比度 ≥ 4.5（正文对白 ≥ 7）；
4. 所有 `border-*-color` 只取自描边一族 + 两个语义边 + 主色；
5. 所有 `border-radius` 只取自已钉的四档（8/12/14/16）+ 药丸（999）；
6. 内容轴左右各 32，消息不越过它；
8. 水线比例 = 完成步 / 总步；
9. `StepBar.lines()` 条数与播报相等且保留 glyph（落盘与「复制详情」依赖它）；
10. 屏幕上的文字里没有 emoji。

第 7（860 档无横向滚动）、11（QSS 无 `image:`）、12（可访问名非空）条各有既有落点：
`test_assistant_panel.py` 的窄窗用例、`test_assistant_guards.py` 的样式守卫、
`test_assistant_panel.py` 的按钮可访问名用例。

`pet/chat/exec_confirm.py`（确认框）自 B7 起也回到这四档圆角上，所以这份文件不再需要
「已知例外」清单：样式表与确认框都不许再出现四档以外的散值。
"""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

from pet.assistant import cards as asst_cards
from pet.assistant import chrome as asst_chrome
from pet.assistant import theme

ROOT = Path(__file__).resolve().parents[1]
SHEET_PATH = ROOT / "pet" / "assistant" / "assistant_styles.qss"

#: 规格 §1.1 的色板（新令牌是 ☆ 那六个）。`FAIL_BG` 沿用代码里的既有值 `#FDECEA`：
#: 规格表写 `#FDEDEB`，§1.1 同一句又要求「不改旧值」，1/255 的差肉眼不可见，按旧值走。
PALETTE = {
    "SURFACE": "#FFFFFF",
    "CANVAS": "#F4F8FF",
    "SIDEBAR_SOFT": "#F8FBFF",
    "CODE_BG": "#EEF2F8",
    "PRIMARY_SOFT": "#E8EFFF",
    "INK": "#202A44",
    "INK_MUTED": "#64708A",
    "PRIMARY": "#4F7BFF",
    "PRIMARY_DEEP": "#335FD6",
    "FAIL": "#D2554E",
    "FAIL_TEXT": "#B03A33",
    "FAIL_BG": "#FDECEA",
    "FAIL_EDGE": "#F2C7C3",
    "WARN": "#9A6A28",
    "WARN_TEXT": "#8A5D1E",
    "WARN_BG": "#FCF2DF",
    "WARN_EDGE": "#F0DFBE",
    "SUCCESS": "#1F7A5C",
    "SUCCESS_BG": "#E7F6EF",
    "BORDER": "#DDE4F0",
    "BORDER_SOFT": "#EBF0F8",
    "BORDER_STRONG": "#C9D5E9",
}

#: 允许出现在 `border-*-color` 里的色值：描边一族 + 两个语义边 + 主色。
BORDER_COLOURS = frozenset({
    PALETTE["BORDER"], PALETTE["BORDER_SOFT"], PALETTE["BORDER_STRONG"],
    PALETTE["FAIL_EDGE"], PALETTE["WARN_EDGE"], PALETTE["PRIMARY"],
})

#: 已钉的四档圆角（§1.4）+ 13（= 外壳 14 − 1px 描边的同心内圆角，算出来的，不是新刻度）
#: + 药丸/正圆的**半高实算值**。Qt 的 QSS **不会**把 `999px` 裁剪成圆（实测：999 画出来
#: 是方块、18 才是正圆），所以药丸一律写半高，并在下面登记它属于哪个已钉尺寸。
RADIUS_TIERS = frozenset({8, 12, 13, 14, 16})
PILL_RADII = {
    3: "6px 侧轨滚动条滑块的半高",
    4: "8px 滚动条滑块的半高",
    11: "22px 签（卡头签 / 免确认徽标 / 取消药丸）的半高",
    18: "36px 发送 / 停止键的半径",
}
RADII = RADIUS_TIERS | frozenset(PILL_RADII)

#: 主色本身只够图形/按钮（§1.1：3.74:1）。白字压在主色上按 WCAG 大字/图形口径取 3.0。
FILL_BACKGROUNDS = frozenset({PALETTE["PRIMARY"]})

#: 「文字压在这个底色上」的**设计意图**清单（同族规则里读不出底色时靠它兜底）：
#: (前景, 底色, 准入线)。准入线 7.0 只给正文，其余 4.5。
TEXT_PAIRS = (
    (PALETTE["INK"], PALETTE["SURFACE"], 7.0),
    (PALETTE["INK"], PALETTE["CANVAS"], 7.0),
    (PALETTE["INK"], PALETTE["SIDEBAR_SOFT"], 7.0),
    (PALETTE["INK"], PALETTE["CODE_BG"], 7.0),
    (PALETTE["INK_MUTED"], PALETTE["SURFACE"], 4.5),
    (PALETTE["INK_MUTED"], PALETTE["CANVAS"], 4.5),
    (PALETTE["INK_MUTED"], PALETTE["SIDEBAR_SOFT"], 4.5),
    ("#FFFFFF", PALETTE["PRIMARY_DEEP"], 4.5),
    (PALETTE["PRIMARY_DEEP"], PALETTE["SURFACE"], 4.5),
    (PALETTE["PRIMARY_DEEP"], PALETTE["PRIMARY_SOFT"], 4.5),
    (PALETTE["FAIL_TEXT"], PALETTE["SURFACE"], 4.5),
    (PALETTE["FAIL_TEXT"], PALETTE["FAIL_BG"], 4.5),
    (PALETTE["WARN_TEXT"], PALETTE["WARN_BG"], 4.5),
    (PALETTE["WARN_TEXT"], PALETTE["SIDEBAR_SOFT"], 4.5),
    (PALETTE["SUCCESS"], PALETTE["SURFACE"], 4.5),
    (PALETTE["SUCCESS"], PALETTE["SUCCESS_BG"], 4.5),
)

_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_HEX = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")

def _template() -> str:
    return SHEET_PATH.read_text(encoding="utf-8")


def _rendered_sheet() -> str:
    """QSS 模板按面板打开时的方式替换令牌（判据看的是**上屏**的那一份）。"""
    return theme.apply_tokens(_template(), theme.stylesheet_values(None))


def _blocks(text: str) -> list[tuple[str, dict[str, str]]]:
    """(选择器, {属性: 值})。QSS 没有嵌套块，按 `}` 逐条切即可。"""
    out: list[tuple[str, dict[str, str]]] = []
    for chunk in _COMMENT.sub("", text).split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls: dict[str, str] = {}
        for part in body.split(";"):
            if ":" not in part:
                continue
            prop, _, value = part.partition(":")
            decls[prop.strip().lower()] = value.strip()
        out.append((" ".join(selector.split()), decls))
    return out


def _is_hex(value: str) -> bool:
    return bool(_HEX.fullmatch(str(value or "").strip()))


# ------------------------------------------------------------- §7.3 第 1–5 条
def test_new_palette_tokens_are_real_tokens():
    """§1.1 的六个新令牌都在 `theme` 与 `TOKENS` 里（QSS 只能通过占位符取到它们）。"""
    for name, value in PALETTE.items():
        assert getattr(theme, name, None) == value, f"theme.{name} 应为 {value}"
        assert theme.TOKENS.get(name) == value, f"theme.TOKENS[{name!r}] 没跟上"


def test_stylesheet_only_uses_palette_colours():
    """第 1 条：替换令牌后，样式表里不残留色板以外的色值。"""
    allowed = {value.upper() for value in PALETTE.values()}
    stray = sorted({found.upper() for found in _HEX.findall(_rendered_sheet())} - allowed)
    assert not stray, f"样式表里有色板以外的色值：{stray}"


def test_every_font_size_is_at_least_twelve():
    """第 2 条：中文最小 12px（11px 及以下一律不许上屏）。"""
    small = []
    for selector, decls in _blocks(_rendered_sheet()):
        size = decls.get("font-size", "")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)px", size)
        if match and float(match.group(1)) < 12:
            small.append((selector, size))
    assert not small, f"字号小于 12px：{small}"


def test_inline_text_pairs_in_the_sheet_meet_contrast():
    """第 3 条（同族规则）：一条规则里同时给了字色与底色时必须够读。"""
    failures = []
    for selector, decls in _blocks(_rendered_sheet()):
        color = decls.get("color", "")
        background = decls.get("background", decls.get("background-color", ""))
        if not (_is_hex(color) and _is_hex(background)):
            continue
        floor = 3.0 if background.upper() in FILL_BACKGROUNDS else 4.5
        ratio = theme.contrast_ratio(color, background)
        if ratio + 1e-9 < floor:
            failures.append(f"{selector}: {color} on {background} = {ratio:.2f} < {floor}")
    assert not failures, failures


def test_intended_text_pairs_meet_contrast():
    """第 3 条（设计意图）：正文 ≥7、次级/语义字 ≥4.5，逐对上机器判。"""
    failures = [
        f"{foreground} on {background} = {theme.contrast_ratio(foreground, background):.2f}"
        f" < {floor}"
        for foreground, background, floor in TEXT_PAIRS
        if theme.contrast_ratio(foreground, background) + 1e-9 < floor
    ]
    assert not failures, failures


def test_border_colours_come_from_the_one_family():
    """第 4 条：描边只用一族三档 + 两个语义边 + 主色。"""
    allowed = {item.upper() for item in BORDER_COLOURS}
    stray = []
    for selector, decls in _blocks(_rendered_sheet()):
        for prop, value in decls.items():
            if not (prop.startswith("border") and prop.endswith("-color")):
                continue
            if str(value).strip().upper() not in allowed:
                stray.append(f"{selector}: {prop}: {value}")
    assert not stray, f"描边色越界：{stray}"


def test_radii_come_from_the_pinned_scale():
    """第 5 条：圆角只取四档 + 同心内圆角 + 药丸半高实算值，不再有 7/10/20/22 散值。"""
    stray = []
    for selector, decls in _blocks(_rendered_sheet()):
        for prop, value in decls.items():
            if "radius" not in prop:
                continue
            match = re.fullmatch(r"(\d+)px", str(value).strip())
            if match is None or int(match.group(1)) not in RADII:
                stray.append(f"{selector}: {prop}: {value}")
    assert not stray, f"圆角越界：{stray}"


def test_pills_never_write_999_because_qt_does_not_round_it(tmp_path):
    """药丸/正圆必须写半高：Qt 的 QSS 不把 999 裁剪成圆（999 画出来是方块）。

    实测证据：36×36 的按钮 `border-radius: 999px` → 方块，`18px` → 正圆。所以这条钉两件事：
    样式表里没有 999；发送/停止键的半径正好是它们 36px 边长的一半。
    """
    sheet = _rendered_sheet()
    assert "border-radius: 999px" not in sheet
    for selector in ("QPushButton#assistant-send", "QPushButton#assistant-stop"):
        decls = [item for name, item in _blocks(sheet) if name == selector]
        assert decls and decls[0].get("border-radius") == "18px", selector
    panel, _service, _ = _panel(tmp_path)
    try:
        assert panel.send_button.width() // 2 == 18
        assert panel.stop_button.width() // 2 == 18
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


# ------------------------------------------------------- §7.3 第 6/8/9/10 条
def _panel(tmp_path):
    from tests.test_assistant_panel import _panel as build

    return build(tmp_path)


def _pump():
    from tests.test_assistant_panel import _pump_deferred

    _pump_deferred()


def test_content_axis_is_32_on_both_sides_and_messages_stay_inside(tmp_path):
    """第 6 条：主区左右内边距都是 32；用户气泡右缘、助手卡左缘都贴这条轴。"""
    from PySide6.QtCore import QPoint

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        margins = panel.conversation_layout.contentsMargins()
        assert (margins.left(), margins.right()) == (32, 32), margins
        bottom = panel.state_label.parent()
        assert bottom.objectName() == "assistant-bottom"
        assert bottom.layout().contentsMargins().left() == 32
        assert bottom.layout().contentsMargins().right() == 32

        panel.set_input_text("把截图归档")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.delta.emit(rid, "看完了。")
        service.finished.emit(rid, "看完了。")
        _pump()

        user, assistant = panel._bubbles[0], panel._bubbles[1]
        viewport_width = panel.conversation.viewport().width()
        user_right = user.surface.mapTo(
            panel.conversation_body, QPoint(user.surface.width(), 0)).x()
        assert user_right <= viewport_width - 32, (user_right, viewport_width)
        assistant_left = assistant.surface.mapTo(panel.conversation_body, QPoint(0, 0)).x()
        assert assistant_left == 32, assistant_left
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def _bubble_with_steps(lines) -> "asst_cards.AssistantBubble":
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "做完了。")
    for line in lines:
        bubble.add_step(line)
    return bubble


def test_code_block_spans_the_card_content_width():
    """代码块宽度 = 卡片内容宽（不随内容收缩，视觉才不参差）。"""
    from tests.test_assistant_panel import app

    text = "看这段：\n\n```python\nprint(1)\n```\n"
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, text)
    try:
        bubble.apply_available_width(700)
        bubble.resize(700, 420)
        bubble.show()
        for _ in range(3):
            app.processEvents()
        block = bubble.code_blocks()[0]
        assert block.width() == bubble.body.width(), (block.width(), bubble.body.width())
        content = bubble.surface.contentsRect().width() - 28
        assert abs(block.width() - content) <= 2, (block.width(), content)
    finally:
        bubble.hide()
        bubble.deleteLater()
        for _ in range(3):
            app.processEvents()


def test_running_step_cancel_is_the_panel_stop_entry(tmp_path):
    """当前步右侧的「取消」接的是**面板的**停止入口（不是第二个私有停止实现）。"""
    from PySide6.QtWidgets import QPushButton

    panel, service, _ = _panel(tmp_path)
    try:
        panel.set_input_text("跑一下测试")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
        _pump()
        bubble = panel._bubbles[-1]
        button = bubble.findChild(QPushButton, "assistant-step-cancel")
        assert button is not None and button.text() == "取消"
        assert bubble._on_cancel.__self__ is panel
        assert bubble._on_cancel.__func__ is type(panel).stop_message
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def test_waterline_ratio_is_finished_steps_over_total():
    """第 8 条：水线比例 = 完成步 / 总步（3/5 → 0.6）；动画时长按 §1.6。"""
    bubble = _bubble_with_steps((
        "📁 看完目录 下载（42 项）",
        "📁 看完目录 tests（37 项）",
        "🖥️ 跑完 pytest -q",
        "第 4 步",
        "第 5 步",
    ))
    try:
        assert len(bubble.steps.steps()) == 5
        assert abs(bubble.waterline.progress_ratio() - 0.6) <= 0.01
        assert asst_cards.WATERLINE_MS == 220
        assert bubble.waterline.duration_ms() == 220
        assert bubble.waterline.duration_ms(asst_cards.STATE_FAILED) == 0
        assert bubble.waterline.duration_ms(asst_cards.STATE_STOPPED) == 0
        assert bubble.waterline.easing_name() == "OutCubic"

        # 完成 = 满；失败保留"做到哪儿"的比例（不假装做完了）
        bubble.set_state(asst_cards.STATE_DONE)
        assert bubble.waterline.progress_ratio() == 1.0
        bubble.set_state(asst_cards.STATE_FAILED)
        assert abs(bubble.waterline.progress_ratio() - 0.6) <= 0.01
    finally:
        bubble.deleteLater()


def test_waterline_is_a_three_pixel_bar_inside_the_card_edge():
    """水线是**卡左内缘 3px** 的自绘竖条（只重绘那条 3px）。"""
    bubble = _bubble_with_steps(("📁 看完目录 下载（42 项）",))
    try:
        line = bubble.waterline
        assert line.parent() is bubble.surface
        assert line.width() == 3
        assert line.objectName() == "assistant-waterline"
        assert line.x() <= 2, "贴卡左内缘，不在缩进里飘着"
    finally:
        bubble.deleteLater()


def test_every_rendered_step_row_says_no_emoji():
    """第 10 条：行首 glyph 在渲染层换成同语义矢量图标，文字里不再有 emoji。"""
    from PySide6.QtWidgets import QLabel

    lines = ("📁 看完目录 下载（42 项）", "✍️ 写完 归档清单.md", "🖥️ 正在跑一条命令：pytest -q")
    bubble = _bubble_with_steps(lines)
    try:
        assert bubble.steps.lines() == list(lines), "落盘原文（含 glyph）一条不许少"
        for row in bubble.steps._rows:
            icon = row.findChild(QLabel, "assistant-step-icon")
            assert icon is not None and not icon.pixmap().isNull(), row.property("kind")
            assert row.property("icon-name") in asst_cards.STEP_ICON_NAMES.values()
        for label in bubble.findChildren(QLabel):
            for glyph in asst_cards._STEP_GLYPHS:
                assert glyph not in label.text(), (label.objectName(), label.text())
    finally:
        bubble.deleteLater()


def test_step_icon_names_cover_both_glyph_groups():
    """图标表由两个 glyph 分组派生：新增 glyph 必须同时给图标（防第二张表漂移）。"""
    covered = asst_cards._READ_ONLY_GLYPHS | asst_cards._WRITE_GLYPHS
    assert set(asst_cards.STEP_ICON_NAMES) == set(covered)
    for name in asst_cards.STEP_ICON_NAMES.values():
        assert name and name.isascii(), name


def test_collapsed_steps_summary_is_the_step_count_only():
    """终态折叠成一句「N 步 ›」（§3 步骤区）。"""
    bubble = _bubble_with_steps(("📁 看完目录 下载（42 项）", "📁 看完目录 tests（37 项）"))
    try:
        bubble.steps.collapse()
        assert bubble.steps.collapsed()
        assert bubble.steps.summary_text() == "2 步 ›", bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_steaming_rows_are_tall_enough_and_offer_cancel():
    """步骤行高 ≥28；进行中的那一步右侧给「取消」（接面板的停止入口）。"""
    from PySide6.QtWidgets import QPushButton

    cancelled = []
    bubble = asst_cards.AssistantBubble(
        asst_cards.ROLE_ASSISTANT, "跑着呢", on_cancel=lambda: cancelled.append(True))
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        for row in bubble.steps._rows:
            assert row.minimumHeight() >= 28
        running = [row for row in bubble.steps._rows
                   if row.property("kind") == asst_cards.STEP_RUNNING]
        assert running, "进行中的那一行要在"
        button = running[0].findChild(QPushButton, "assistant-step-cancel")
        assert button is not None and button.text() == "取消"
        assert button.accessibleName()
        button.click()
        assert cancelled == [True]
        # 非进行中的行没有取消键
        assert not [row for row in bubble.steps._rows
                    if row.property("kind") != asst_cards.STEP_RUNNING
                    and row.findChild(QPushButton, "assistant-step-cancel") is not None]
    finally:
        bubble.deleteLater()


# --------------------------------------------------------------- 交付单三行
def test_delivery_facts_show_only_what_is_actually_known():
    """三行交付语（动了什么 / 没动什么 / 下一步）只放能可靠拿到的事实。"""
    # 一步都没跑：没动什么 = 事实；动了什么 / 下一步 都取不到 → 不显示
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.finish("看完了。")
        facts = dict(bubble.facts.rows())
        assert facts.get("没动什么", "") == bubble.file_fact()
        assert "没有被改动" in facts.get("没动什么", "")
        assert "动了什么" not in facts and "下一步" not in facts
    finally:
        bubble.deleteLater()

    # 写类动作跑过：动了什么 = 计数；没动什么 取不到 → 不显示
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("✍️ 写完 归档清单.md")
        bubble.add_step("✍️ 写完 归档清单-2.md")
        bubble.add_step("📦 移动完 截图")
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.finish("归档完了。")
        facts = dict(bubble.facts.rows())
        assert "动了什么" in facts
        assert facts["动了什么"] == "动了 3 次：写文件 2 次、移动文件 1 次。"
        assert "没动什么" not in facts, "有写动作时不许说'没动文件'"
    finally:
        bubble.deleteLater()

    # 下一步只在最后一句是问句时显示（问句原样给出，不改写）
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.finish("杂项还没分。要我把杂项也归档吗？")
        assert dict(bubble.facts.rows())["下一步"] == "要我把杂项也归档吗？"
    finally:
        bubble.deleteLater()

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.finish("归档完了，没有遗留。")
        assert "下一步" not in dict(bubble.facts.rows())
    finally:
        bubble.deleteLater()


def test_failed_card_is_white_and_signed_but_not_a_red_slab():
    """失败卡（D2）：白底 + 左水线 FAIL + 卡头签「没做成」+ 原因行 FAIL_TEXT。"""
    sheet = _rendered_sheet()
    rule = sheet.split('QFrame#assistant-bubble[role="assistant"][state="failed"] {', 1)[1]
    rule = rule[:200]
    assert "background: %s" % PALETTE["SURFACE"] in rule, "失败卡和成功卡一样是白底"
    assert PALETTE["FAIL_BG"] not in rule
    reason = [decls for selector, decls in _blocks(sheet)
              if "assistant-conclusion" in selector and '[state="failed"]' in selector]
    assert reason, "失败卡的原因行要有一条按失败态上色的规则"
    assert reason[0].get("color", "").upper() == PALETTE["FAIL_TEXT"]

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.fail("模型服务说额度不够")
        assert bubble.state_tag.text() == "没做成"
        assert bubble.waterline.mode() == asst_cards.STATE_FAILED
        assert "额度" in bubble.conclusion()
        assert bubble.retry_button.property("variant") == "primary-small"
    finally:
        bubble.deleteLater()


# --------------------------------------------------------------- B4 卡头与徽标
def test_b4_the_card_head_is_forty_four_pixels_and_carries_every_fact(tmp_path):
    """§3 消息流：卡头 44 = 头像 28 + 名称 13/600 + 状态签 + 用时（等宽）+「N 步 ›」+ ⋯。"""
    from PySide6.QtWidgets import QLabel, QPushButton

    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        panel.set_input_text("把截图归档")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.activity.emit(rid, "status", "📁 看完目录 下载（42 项）")
        service.activity.emit(rid, "status", "✍️ 写完 归档清单.md")
        service.finished.emit(rid, "归档完了。")
        _pump()

        bubble = panel._bubbles[-1]
        head = bubble.surface.findChild(QWidget, "assistant-bubble-head")
        assert head is not None, "卡头要是一个可测量的容器"
        assert head.height() == asst_cards.CARD_HEAD_HEIGHT == 44, head.height()
        # 名称 13/600（QSS 那条规则的同一份）
        role_rule = [decls for selector, decls in _blocks(_rendered_sheet())
                     if selector == "QLabel#assistant-role"]
        assert role_rule and role_rule[0].get("font-size") == "13px"
        assert role_rule[0].get("font-weight") == "600"
        # 用时：等宽数字，只在终态给出事实
        elapsed = bubble.elapsed_label
        assert elapsed.objectName() == "assistant-bubble-elapsed"
        assert elapsed.font().family() == theme.mono_family(), elapsed.font().family()
        # 「N 步 ›」在**卡头里**（不再挂在卡片正文中间）
        toggle = bubble.steps.toggle
        assert bubble.steps.summary_text() == "2 步 ›"
        assert toggle.isAncestorOf(head) is False
        assert head.isAncestorOf(toggle), "折叠摘要要排到卡头右侧"
        # ⋯ 菜单：复制结论 / 重试 / 打开记录（后两项有名有实的后端入口）
        menu_button = head.findChild(QPushButton, "assistant-card-menu")
        assert menu_button is not None and menu_button.text() == "⋯"
        assert menu_button.accessibleName()
        menu = bubble.build_card_menu()
        try:
            labels = [action.text() for action in menu.actions() if not action.isSeparator()]
            assert labels == ["复制结论", "重试", "打开记录"], labels
        finally:
            menu.deleteLater()
        # 状态签是 22px 药丸（签与徽标同一把尺）
        assert bubble.state_tag.height() == 22, bubble.state_tag.height()
        assert bubble.state_tag.text() == "做完了"
        assert isinstance(bubble.state_tag, QLabel)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


class _Clock:
    """可推进的时钟（用时是"起止之差"，不是墙上时间——测试要能确定地推进它）。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_b4_elapsed_time_is_a_fact_only_after_the_turn_ends():
    """用时只在终态出现（进行中不猜、不跑秒表）；格式按秒/分给，等宽数字。"""
    clock = _Clock()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "跑着", clock=clock)
    try:
        assert bubble.elapsed_text() == "", "进行中还没有'用时'这个事实"
        bubble.set_state(asst_cards.STATE_STREAMING)
        assert bubble.elapsed_text() == ""
        assert bubble.elapsed_label.isHidden()

        clock.now += 72.4
        bubble.finish("做完了。")
        assert bubble.elapsed_text() == "1 分 12 秒", bubble.elapsed_text()
        assert bubble.elapsed_label.text() == "1 分 12 秒"
        assert not bubble.elapsed_label.isHidden()
    finally:
        bubble.deleteLater()

    clock = _Clock()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", clock=clock)
    try:
        clock.now += 3.2
        bubble.fail("额度不够")
        assert bubble.elapsed_text() == "3 秒"
    finally:
        bubble.deleteLater()

    # 短于一秒不显示（"0 秒"不是事实，是噪声）
    clock = _Clock()
    short = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", clock=clock)
    try:
        clock.now += 0.4
        short.finish("完了")
        assert short.elapsed_text() == ""
        assert short.elapsed_label.isHidden()
    finally:
        short.deleteLater()


def test_b4_the_card_menu_only_lists_entries_with_a_real_backend(tmp_path):
    """`⋯` 菜单三项都有真入口：复制结论（剪贴板）/ 重试（retry_requested）/ 打开记录（面板）。"""
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        panel.set_input_text("归档一下")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.error.emit(rid, "额度不够")
        _pump()
        bubble = panel._bubbles[-1]
        menu = bubble.build_card_menu()
        try:
            actions = {action.text(): action for action in menu.actions()
                       if not action.isSeparator()}
            assert set(actions) == {"复制结论", "重试", "打开记录"}
            # 复制结论：真的把结论写进剪贴板
            actions["复制结论"].trigger()
            _pump()
            clipboard = QGuiApplication.clipboard()
            assert "额度" in clipboard.text()
            # 重试：走面板的重试入口（= 把上一条用户消息重发一次）
            before = len(service.sent)
            actions["重试"].trigger()
            _pump()
            assert len(service.sent) == before + 1
            # 打开记录：打开抽屉的任务记录页
            actions["打开记录"].trigger()
            _pump()
            assert panel.drawer_page() == "task_log"
        finally:
            menu.deleteLater()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b4_the_trust_badge_is_a_shield_on_a_22px_pill(tmp_path):
    """§3 免确认徽标：16px 盾形矢量图标 + 文字，药丸高 22（半径 = 半高），只在升档时可见。"""
    from PySide6.QtWidgets import QWidget

    from pet.context_menus import icons as icon_provider
    from tests.test_assistant_panel import _panel, _pump_deferred

    # 盾形是共享 provider 的一条真分支（不是"认不出就画个圆"的兜底）
    from PySide6.QtGui import QPixmap

    host = QWidget()
    try:
        shield = icon_provider.vector_widget_icon(host, "shield", 16).pixmap(QPixmap(16, 16).size())
        fallback = icon_provider.vector_widget_icon(host, "no-such-icon-name", 16).pixmap(
            QPixmap(16, 16).size())
        assert not shield.isNull()
        assert shield.toImage() != fallback.toImage(), "shield 必须是真分支，不能落到兜底圆"
    finally:
        host.deleteLater()

    sheet = _rendered_sheet()
    badge_rule = [decls for selector, decls in _blocks(sheet)
                  if selector == "QPushButton#assistantExecTrustBadge"]
    assert badge_rule, "徽标要有一条 QSS 规则"
    decls = badge_rule[0]
    # 高度由 Python 侧 `setFixedHeight(22)` 钉：QSS 的 min/max-height 量的是**内容盒**，
    # 加 1px 描边会变成 24（实测），所以样式表里不许再写高度，半径写半高 11。
    assert "min-height" not in decls and "max-height" not in decls
    assert decls.get("border-radius") == "11px", "药丸半径 = 半高 22/2"
    assert decls.get("color", "").upper() == PALETTE["FAIL_TEXT"]
    assert decls.get("background", "").upper() == PALETTE["FAIL_BG"]
    assert decls.get("border", "").upper().endswith(PALETTE["FAIL_EDGE"])

    panel, _, cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        badge = panel.exec_trust_badge
        assert isinstance(badge, QWidget)
        assert badge.isHidden(), "默认（逐条确认）不出现"
        cfg.set("chat_agent_exec", True)
        cfg.set("chat_agent_exec_trust_mode", "always")
        assert cfg.save() is True
        panel.refresh_status()
        _pump()
        assert not badge.isHidden()
        assert badge.height() == 22, badge.height()
        assert badge.text() == "免确认执行", "文案一个字不动"
        assert badge.accessibleName() == "免确认执行（完全授权）"
        assert badge.iconSize().width() == 16
        assert not badge.icon().isNull()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b5_the_rail_radii_are_theme_constants():
    """侧轨自绘件的两个圆角收进 `theme`（Python 侧不再有 9.0/6.0 这种散值）。"""
    collected = []
    delegate = asst_chrome.RailItemDelegate()
    try:
        collected = [delegate.highlight_radius(), delegate.action_radius()]
    finally:
        delegate.deleteLater()
    assert collected == [theme.RADIUS_RAIL_ROW, theme.RADIUS_RAIL_ACTION]
    for value in collected:
        assert value in RADIUS_TIERS, value
