# -*- coding: utf-8 -*-
"""助手面板的视觉令牌与版式判据（设计规格 2026-10-26 §7.3）。

本文件只钉**能机器判的**那几条，不评价好看不好看：

1. 渲染后的样式表里每个色值都在规格 §1.1 的色板里；
2. 所有 `font-size` ≥ 12（中文最小字号是硬线）；
3. 文字对底色的对比度 ≥ 4.5（正文对白 ≥ 7）；
4. 所有 `border-*-color` 只取自描边一族 + 两个语义边 + 主色；
5. 所有 `border-radius` 只取自已钉的四档（8/12/14/16）+ 药丸（999）；
6. 内容轴左右各 32，消息不越过它；
8. 工作单水线、每轮状态签与角色名已撤掉（反向守卫）；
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

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget

from pet.assistant import cards as asst_cards
from pet.assistant import chrome as asst_chrome
from pet.assistant import theme
from pet.assistant import mode_chip

ROOT = Path(__file__).resolve().parents[1]
SHEET_PATH = ROOT / "pet" / "assistant" / "assistant_styles.qss"

#: 第五版设计合同（女仆蓝白，`.ui-craft/tokens.md` 目标规格，2026-12-20）的实际色板。
#: 暖米纸面（第四版）随整体观感否定退场；高饱和亮蓝同样不回归。
PALETTE = {
    "SURFACE": "#FBFAF7",
    "CANVAS": "#F3F0EA",
    "SIDEBAR_SOFT": "#FBFAF7",
    "CODE_BG": "#F3F0EA",
    "PRIMARY_SOFT": "#E8EDF2",
    "INK": "#293247",
    "INK_MUTED": "#64635F",
    "PRIMARY": "#315F9F",
    "PRIMARY_DEEP": "#274D84",
    "NAVY": "#203A64",
    "NAVY_TEXT": "#FFFFFF",
    "NAVY_MUTED": "#DCE7F8",
    "NAVY_HOVER": "#2B4C7D",
    "NAVY_ACTIVE": "#EAF0F9",
    "FAIL": "#A33D43",
    "FAIL_TEXT": "#A33D43",
    "FAIL_BG": "#FBECEF",
    "FAIL_EDGE": "#E9C9CD",
    "WARN": "#7A5B22",
    "WARN_TEXT": "#7A5B22",
    "WARN_BG": "#F6F0E0",
    "WARN_EDGE": "#E4D6B4",
    #: 2026-11-25 状态色批：成功是**自己的一支绿**（改前是 `WATER`，于是"一切正常"与
    #: 品牌蓝的普通元素同色——用户那句"设置里混成一团"就是它）。
    "SUCCESS": "#28634F",
    "SUCCESS_SOFT": "#E8F3EC",
    "SUCCESS_EDGE": "#BFDCC9",
    "SUCCESS_BG": "#E8F3EC",
    "INLINE_SUCCESS": "#28634F",
    "INLINE_FAILURE": "#A33D43",
    "INLINE_WARNING": "#7A5B22",
    "INLINE_INK": "#293247",
    "INLINE_MUTED": "#64635F",
    "INLINE_META": "#64635F",
    "INLINE_RULE": "#E8E3DA",
    "INLINE_HOVER": "#E8EDF2",
    "BORDER": "#E8E3DA",
    "BORDER_SOFT": "#E8E3DA",
    "BORDER_STRONG": "#D8D0C3",
    #: v4 的语义令牌；旧名保留为兼容别名，QSS 可同时引用两套。
    "PAPER": "#FBFAF7",
    "SINK": "#F3F0EA",
    "FIELD": "#FFFEFB",
    "LINE": "#E8E3DA",
    "LINE_STRONG": "#D8D0C3",
    "INK_2": "#3B4354",
    "INK_3": "#64635F",
    #: 第三档灰（元信息）：`theme.INK_4`
    "INK_4": "#6B7280",
    #: 设置页表面阶梯：页面底 = `PAPER`，洗色落同一支冷阶（2026-12-20 女仆蓝白）。
    "SURFACE_PAGE": "#FBFAF7",
    "SURFACE_HOVER": "#F5F1EA",
    "SURFACE_SELECTED": "#E8EDF2",
    "SURFACE_RULE": "#ECE6DC",
    "WATER": "#315F9F",
    "WATER_SOFT": "#E8EDF2",
    "DANGER": "#A33D43",
    "DANGER_SOFT": "#FBECEF",
    "GILT": "#B08A46",
}

#: Kimi Code 形式基准新增的一套灰阶、强调色与浅底；旧色板仍允许用于未迁移的表面。
#: 2026-11-21 清账：`assistant_styles.qss` 已经零字面色，这一组只剩"将来万一有
#: 独立第三方色（语法高亮等）时可以登记"的位置；第二支蓝 `#3B5BDB` 与三档灰已从名单里
#: 撤掉——把它们留在允许集合里，等于允许它们重新长回来。
KIMI_COLOURS = frozenset({
    "#9AA0A8", "#2F8F5B", "#B4740F", "#E6E8EC", "#F7F8FA", "#EDEFF3", "#EEF0F3",
})

#: 允许出现在 `border-*-color` 里的色值：描边一族 + 三个语义边 + 主色。
#: 2026-11-25 状态色批：语义边从两个变三个（`SUCCESS_EDGE` 加进来）——成功签与失败签
#: 同构，它必须有自己那一支淡边框。
BORDER_COLOURS = frozenset({
    PALETTE["BORDER"], PALETTE["BORDER_SOFT"], PALETTE["BORDER_STRONG"],
    PALETTE["FAIL_EDGE"], PALETTE["WARN_EDGE"], PALETTE["SUCCESS_EDGE"],
    PALETTE["PRIMARY"], PALETTE["SUCCESS"], PALETTE["INLINE_RULE"],
    "#E6E8EC",
})

#: 已钉的圆角 + 功能 chrome 的 6/10 + 13（= 外壳 14 − 1px 描边的同心内圆角）
#: + 药丸/正圆的**半高实算值**。Qt 的 QSS **不会**把 `999px` 裁剪成圆（实测：999 画出来
#: 是方块、18 才是正圆），所以药丸一律写半高，并在下面登记它属于哪个已钉尺寸。
#: 2026-11-21（视觉重做，用户口径 + Kimi Code 实截图）：新增 **20**（活动卡 / 审批卡）
#: 与 **24**（composer）两档——"运行活动卡与 composer 是明确的大圆角表面"，它们不是
#: 新的散值，而是 `theme.RADIUS_ACTIVITY` / `RADIUS_COMPOSER` 两个令牌；卡内软底 12 仍落在
#: 已钉的 12 档上（= 20 − 8，内外同心）。
RADIUS_TIERS = frozenset({0, 4, 6, 8, 10, 12, 13, 14, 16, 18, 20, 24})
#: 4 是 A3 新增的一档（2026-10-29）：用户引文只有**右**侧两个角是圆的，4px 让"这是一段
#: 引文"与"这是一个卡片"区分开；它不复用 8（字段档），否则引文看起来又是一张输入框。
PILL_RADII = {
    3: "6px 侧轨滚动条滑块的半高",
    4: "8px 滚动条滑块的半高",
    11: "22px 签（卡头签 / 免确认徽标 / 取消药丸）的半高",
    18: "36px 发送 / 停止键的半径",
}
RADII = RADIUS_TIERS | frozenset(PILL_RADII)

#: 第四版主色对白字 6.21:1，已经够正文；不再给任何底色开 3.0 的图形豁免。
FILL_BACKGROUNDS: frozenset[str] = frozenset()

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
    ("#FFFFFF", PALETTE["PRIMARY"], 4.5),
    ("#FFFFFF", PALETTE["PRIMARY_DEEP"], 4.5),
    (PALETTE["PRIMARY_DEEP"], PALETTE["SURFACE"], 4.5),
    (PALETTE["PRIMARY_DEEP"], PALETTE["PRIMARY_SOFT"], 4.5),
    (PALETTE["FAIL_TEXT"], PALETTE["SURFACE"], 4.5),
    (PALETTE["FAIL_TEXT"], PALETTE["FAIL_BG"], 4.5),
    (PALETTE["FAIL_TEXT"], PALETTE["SURFACE"], 4.5),
    (PALETTE["WARN_TEXT"], PALETTE["WARN_BG"], 4.5),
    (PALETTE["WARN_TEXT"], PALETTE["SIDEBAR_SOFT"], 4.5),
    (PALETTE["SUCCESS"], PALETTE["SURFACE"], 4.5),
    (PALETTE["SUCCESS"], PALETTE["SUCCESS_BG"], 4.5),
    #: 2026-11-25 状态色批：成功绿也要能在纯白（设置页字段面）与它自己的淡底上读，
    #: 白字反过来压在绿上（`StatusGlyph` 的对勾是白笔画）同样 ≥4.5。
    (PALETTE["SUCCESS"], PALETTE["FIELD"], 4.5),
    ("#FFFFFF", PALETTE["SUCCESS"], 4.5),
    (PALETTE["INK"], PALETTE["SUCCESS_BG"], 7.0),
)

_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_HEX = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")

def _template() -> str:
    return SHEET_PATH.read_text(encoding="utf-8")


def _rendered_sheet() -> str:
    """QSS 模板按面板打开时的方式替换令牌（判据看的是**上屏**的那一份）。"""
    return _COMMENT.sub("", theme.apply_tokens(_template(), theme.stylesheet_values(None)))


def _blocks(text: str) -> list[tuple[str, dict[str, str]]]:
    """按 QSS 规则顺序返回 (单个选择器, {属性: 值})，逗号分组共享声明。"""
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
        out.extend((" ".join(name.split()), decls) for name in selector.split(","))
    return out


def _is_hex(value: str) -> bool:
    return bool(_HEX.fullmatch(str(value or "").strip()))


# ------------------------------------------------------------- §7.3 第 1–5 条
def test_new_palette_tokens_are_real_tokens():
    """§1.1 的六个新令牌都在 `theme` 与 `TOKENS` 里（QSS 只能通过占位符取到它们）。"""
    for name, value in PALETTE.items():
        assert getattr(theme, name, None) == value, f"theme.{name} 应为 {value}"
        assert theme.TOKENS.get(name) == value, f"theme.TOKENS[{name!r}] 没跟上"


def test_success_is_its_own_hue_and_never_the_primary():
    """成功是**自己的一支绿**，不是主色——这一条就是本批（2026-11-25 状态色批）的病根。

    改前 `theme.SUCCESS = theme.WATER`：于是"连上了 / 密钥在 / 任务完成"与"品牌蓝的普通
    元素"在屏上完全同色，设置页状态行的 `tone="ok"`、步骤图形的 done、鱼群行的「可用」
    全都退化成同一团蓝——用户原话「设置里混成一团、没有明确区分」。

    这条钉三件事：① 成功与主色不是同一个值；② 行内成功那档跟着成功走；
    ③ 成功那一族与危险/警告**三族同构**（图形色 + 淡底 + 淡边框各就各位，不许只有一支）。
    """
    assert theme.SUCCESS != theme.WATER, "成功与主色必须分家"
    assert theme.INLINE_SUCCESS == theme.SUCCESS
    # 三族同构：图形色 + 淡底 + 淡边框。少任何一支，"这一格现在是好的"就画不出一整格。
    for name, soft, edge in (
        ("SUCCESS", theme.SUCCESS_SOFT, theme.SUCCESS_EDGE),
        ("DANGER", theme.DANGER_SOFT, theme.FAIL_EDGE),
        ("WARN", theme.WARN_BG, theme.WARN_EDGE),
    ):
        assert isinstance(soft, str) and soft.startswith("#"), (name, soft)
        assert isinstance(edge, str) and edge.startswith("#"), (name, edge)
        assert soft != edge, (name, soft, edge)
    # 淡底不许与主色的淡底撞车（撞了就等于把两族又并回去）
    assert theme.SUCCESS_SOFT != theme.WATER_SOFT

    # 状态图形跟着换：任务记录 / 活动卡里"已完成"那枚对勾自动吃到这支绿，
    # 而"进行中"仍是主色——两支色相，不再是"同为蓝、只看形状"。
    from pet.assistant.status_glyph import STATE_DONE, STATE_RUNNING, StatusGlyph
    from tests.test_assistant_panel import app as application

    application.processEvents()
    done = StatusGlyph(STATE_DONE)
    running = StatusGlyph(STATE_RUNNING)
    try:
        assert done.color() == theme.SUCCESS
        assert running.color() == theme.INLINE_ACTIVE == theme.WATER
        assert done.color() != running.color(), "完成与进行中不许同色"
    finally:
        done.deleteLater()
        running.deleteLater()


def test_the_settings_status_row_paints_ok_in_the_success_green():
    """设置页状态行 `tone="ok"` 上屏的颜色 = `theme.SUCCESS`（**不是** WATER）。

    `settings_visual.qss:94` 那条规则把 `tone="ok"` 指向 `__INLINE_SUCCESS__`，所以这条
    判据同时钉住了"令牌改对了"和"那条规则真的匹配到了控件"——只改令牌而选择器不匹配，
    屏上还是灰的（用户看到的就是"状态色没生效"）。

    宿主按真实结构摆：面板把 `assistant_styles.qss` 挂在面板上（`panel.setStyleSheet`），
    `SettingsHost` 把 `settings_visual.qss` 挂在自己身上，状态行是那个嵌进去的
    `QDialog#ai-settings-window` 的孩子——两份样式表缺一份，`[tone="ok"]` 就不在屏上。
    """
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout, QWidget

    from pet.assistant import settings_visual
    from tests.test_assistant_panel import app as application

    previous = application.styleSheet()
    application.setStyleSheet(theme.stylesheet(None))
    host = QWidget()
    host.setObjectName("assistant-settings-host")
    host.setStyleSheet(settings_visual.stylesheet())
    window = QDialog(host)
    window.setObjectName("ai-settings-window")
    layout = QVBoxLayout(window)
    label = QLabel("已连上", window)
    label.setObjectName("ai-settings-status")
    label.setProperty("tone", "ok")
    layout.addWidget(label)
    host.show()
    try:
        for _ in range(3):
            application.processEvents()
        colour = label.palette().color(QPalette.ColorRole.WindowText).name().upper()
        assert colour == theme.SUCCESS.upper(), (colour, theme.SUCCESS)
        assert colour != theme.WATER.upper(), "状态行的成功态不许再是主色"
    finally:
        host.close()
        host.deleteLater()
        application.setStyleSheet(previous)


def test_stylesheet_only_uses_palette_colours():
    """第 1 条：替换令牌后，样式表里不残留色板以外的色值。"""
    sheet = _rendered_sheet()
    allowed = {value.upper() for value in PALETTE.values()} | KIMI_COLOURS
    stray = sorted({found.upper() for found in _HEX.findall(sheet)} - allowed)
    assert not stray, f"样式表里有色板以外的色值：{stray}"
    # 旧亮蓝也不许通过 rgba 通道偷回来（hex 守卫看不见它）。
    assert "79, 123, 255" not in sheet
    assert "#4F7BFF" not in sheet.upper()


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
            disclosure = selector in ("QPushButton#assistant-inline-disclosure:hover",
                                      "QPushButton#assistant-inline-disclosure:focus")
            if disclosure:
                assert value == "6px", (selector, prop, value)
            else:
                match = re.fullmatch(r"(\d+)px", str(value).strip())
                if match is None or int(match.group(1)) not in RADII:
                    stray.append(f"{selector}: {prop}: {value}")
    assert not stray, f"圆角越界：{stray}"


def test_pills_never_write_999_because_qt_does_not_round_it(tmp_path):
    """药丸/正圆必须写半高：Qt 的 QSS 不把 999 裁剪成圆（999 画出来是方块）。

    实测证据：36×36 的按钮 `border-radius: 999px` → 方块，`18px` → 正圆。所以这条钉两件事：
    样式表里没有 999；发送/停止键的半径正好是它们 32px 边长的一半（设计侧本轮 36 → 32）。
    """
    sheet = _rendered_sheet()
    assert "border-radius: 999px" not in sheet
    for selector in ("QPushButton#assistant-send", "QPushButton#assistant-stop"):
        decls = [item for name, item in _blocks(sheet) if name == selector]
        # 设计侧本轮把输入区的附件/发送/停止键统一为 32×32，半径随之为半高 16（原 18px）。
        assert decls and decls[0].get("border-radius") == "16px", selector
    panel, _service, _ = _panel(tmp_path)
    try:
        # 同上：32px 边长的一半是 16，不是旧令牌的 18。
        assert panel.send_button.width() // 2 == 16
        assert panel.stop_button.width() // 2 == 16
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


def test_the_content_axis_is_the_same_edge_for_title_body_and_input(tmp_path):
    """第 6 条（A1 改写）：主区左右留白不再是固定 32，而是 `min(760, 可用 − 48)`
    之后剩下的**内容轴**；细头标题、正文、输入区共用同一条边缘。

    原文断言 `(margins.left(), margins.right()) == (32, 32)`：那是"侧轨 + 主区"两列
    时代的主区内边距。单列外壳把列居中在 760 上限里，940 档实测轴 = 77。
    """
    from PySide6.QtCore import QPoint

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        axis = panel.content_axis()
        margins = panel.conversation_layout.contentsMargins()
        assert (margins.left(), margins.right()) == (axis, axis), margins
        assert axis >= theme.CONTENT_AXIS_MIN
        assert panel._header_row.contentsMargins().left() == axis, "细头标题同一条轴"
        bottom = panel.state_label.parent()
        assert bottom.objectName() == "assistant-bottom"
        assert bottom.layout().contentsMargins().left() == axis
        assert bottom.layout().contentsMargins().right() == axis

        panel.set_input_text("把截图归档")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.delta.emit(rid, "看完了。")
        service.finished.emit(rid, "看完了。")
        _pump()

        user, assistant = panel._bubbles[0], panel._bubbles[1]
        viewport_width = panel.conversation.viewport().width()
        user_left = user.surface.mapTo(panel.conversation_body, QPoint(0, 0)).x()
        user_right = user.surface.mapTo(
            panel.conversation_body, QPoint(user.surface.width(), 0)).x()
        # 2026-11-01 结构回接：用户消息回到**右对齐**，所以钉的是"右缘同轴"——
        # 气泡右边贴住内容轴的右缘（A3 那版钉的是左缘，那是左引文时代的判据）。
        body_width = panel.conversation_body.width()
        raster_slack = 8
        assert user_right == body_width - axis - raster_slack, (
            user_right, body_width, viewport_width, axis)
        assert user_left >= axis, (user_left, axis)
        avatar_left = assistant.avatar.mapTo(panel.conversation_body, QPoint(0, 0)).x()
        assistant_left = assistant.surface.mapTo(panel.conversation_body, QPoint(0, 0)).x()
        assert avatar_left == axis, (
            avatar_left, axis, assistant.geometry(), assistant.avatar.geometry(),
            assistant._row.geometry(), assistant._row.contentsMargins(),
            panel.conversation_layout.contentsMargins())
        # 回合头与正文共享内容轴，不再从头像外栏额外缩进。
        assert assistant_left == axis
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
        # 助手正文无卡片内边距，代码块直接铺满正文内容宽。
        content = bubble.surface.contentsRect().width()
        assert abs(block.width() - content) <= 2, (block.width(), content)
    finally:
        bubble.hide()
        bubble.deleteLater()
        for _ in range(3):
            app.processEvents()


def test_the_running_step_offers_no_second_stop_entry(tmp_path):
    """P1-3：当前步右侧那颗「取消」药丸已撤掉——执行中只留输入区那一个停止键。

    反向守卫：步骤行里不许再长出第二个停止入口（同一个动作两个按钮，用户不知道点哪个，
    而且那颗药丸还把步骤文字挤窄）。停止仍然走 `panel.stop_message` 这一条唯一入口。
    """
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
        assert bubble.findChild(QPushButton, "assistant-step-cancel") is None
        assert not [row for row in bubble.steps._rows if row.findChild(QPushButton)]
        assert panel.stop_button.isHidden() is False, "唯一的停止键在输入区"
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def test_waterline_and_state_pills_are_gone():
    """反向守卫：第四版已撤掉工作单水线与每轮状态签，不许再加回来。"""
    assert not hasattr(asst_cards, "WaterLine")
    assert not hasattr(asst_cards, "WATERLINE_MS")
    assert not hasattr(asst_cards, "STATE_TAGS")
    bubble = _bubble_with_steps(("📁 看完目录 下载（42 项）",))
    try:
        assert not hasattr(bubble, "waterline")
        assert bubble.state_tag is None
        assert bubble.role_label.text() == "肥鱼"
        # 状态签与水线仍然不许回来；稳定回合头只保留身份与真实工作摘要。
        assert bubble.findChild(QWidget, "assistant-waterline") is None
        assert bubble.findChild(QWidget, "assistant-bubble-state") is None
    finally:
        bubble.deleteLater()


def test_every_rendered_step_row_says_no_emoji():
    """第 10 条：统一状态符号取代类型图标，文字里不再有 emoji。"""
    from PySide6.QtWidgets import QLabel

    lines = ("📁 看完目录 下载（42 项）", "✍️ 写完 归档清单.md", "🖥️ 正在跑一条命令：pytest -q")
    bubble = _bubble_with_steps(lines)
    try:
        assert bubble.steps.lines() == list(lines), "落盘原文（含 glyph）一条不许少"
        from pet.assistant.status_glyph import StatusGlyph

        for row in bubble.steps._rows:
            assert row.findChild(QLabel, "assistant-step-icon") is None
            # 状态是**自绘**图形（2026-11-21 清账：不再用 ✓/✕/●/○ 字体字符）
            glyph = row.findChild(StatusGlyph)
            assert glyph is not None and glyph.state() in {
                "done", "running", "failed", "stopped", "pending"}
            assert not [label.text() for label in row.findChildren(QLabel)
                        if set(label.text()) & set("✓✕●○")], row.objectName()
        for label in bubble.findChildren(QLabel):
            for glyph in set(asst_cards._STEP_GLYPHS) - {"✓", "✕", "●", "○", "…", "·"}:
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


def test_steaming_rows_are_tall_enough_and_offer_no_cancel():
    """步骤行高 24px；进行中的那一步**没有**自己的取消键（只留运行态停止）。"""
    from PySide6.QtWidgets import QPushButton

    _a4_app()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "跑着呢")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        for row in bubble.steps._rows:
            header = row.findChild(QWidget)
            assert header is not None and header.height() == asst_cards.ACTION_ROW_HEIGHT
        running = [row for row in bubble.steps._rows
                   if row.property("kind") == asst_cards.STEP_RUNNING]
        assert running, "进行中的那一行要在"
        assert running[0].findChild(QPushButton, "assistant-step-cancel") is None
        assert not bubble.findChildren(QPushButton, "assistant-step-cancel")
    finally:
        bubble.deleteLater()


# ------------------------------------------- 反向守卫：三行交付语不许加回来
def test_the_card_has_no_delivery_facts_rows_and_no_builders_for_them():
    """三行「动了什么 / 没动什么 / 下一步」已按主人反馈整块撤掉。

    这条是**反向守卫**：卡里不许再出现那一块的控件，`cards` 里也不许再导出只会喂它
    的名字——否则下次谁顺手加回来，其它用例照样是绿的。
    """
    for gone in ("DeliveryFacts", "FACT_ROWS", "changed_fact", "next_step_fact"):
        assert not hasattr(asst_cards, gone), f"{gone} 已经撤掉，不许再加回来"

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("✍️ 写完 归档清单.md")
        bubble.finish("归档完了。要我把杂项也归档吗？")
        names = {child.objectName() for child in bubble.findChildren(QWidget)}
        for gone in ("assistant-bubble-facts", "assistant-facts",
                     "assistant-fact-row", "assistant-fact-name",
                     "assistant-fact-value"):
            assert gone not in names, f"卡里又出现了 {gone}"
        assert not hasattr(bubble, "facts"), "气泡上不许再挂三行那一块控件"
        # 既有的诚实性说明（失败卡上那句）不是这三行，仍然在
        assert bubble.file_fact_label.objectName() == "assistant-file-fact"
    finally:
        bubble.deleteLater()


def test_a3_the_user_quote_is_a_soft_right_bubble_not_a_primary_slab():
    """用户目标是整行浅底简报：字段档圆角与墨色正文。"""
    sheet = _rendered_sheet()
    quote = [decls for selector, decls in _blocks(sheet)
             if selector.strip() == 'QFrame#assistant-bubble[role="user"]']
    assert len(quote) == 1, "用户气泡只能有一条底色规则"
    decls = quote[0]
    assert decls.get("background", "").upper() == theme.PRIMARY_SOFT.upper()
    assert "border-left" not in decls, "软气泡不再用左侧竖线"
    assert decls.get("border") == "none"
    assert decls.get("border-radius") == f"{theme.RADIUS_FIELD}px"
    body = [decls for selector, decls in _blocks(sheet)
            if selector.strip() == 'QFrame#assistant-bubble[role="user"] QLabel#assistant-bubble-body']
    assert body, "气泡正文要有自己的字色规则"
    assert body[-1].get("color", "").upper() == theme.INK.upper(), "浅底上是墨色正文，不是白字"
    # 判据读令牌：软底与墨色都来自 theme，字面色在 2026-11-21 的清账里已经清零
    assert theme.contrast_ratio(theme.INK, theme.SINK) >= 7.0


def test_failed_reply_keeps_the_terminal_node_without_a_color_block():
    """失败：终点节点 + 红字原因 + 重试/详情；**不上整面色块**，也不再有状态签与水线。

    历史：这条用例原名 `test_failed_reply_is_a_light_error_block_not_a_red_slab`，
    当时的目标是"淡红底而不是大红板"。设计稿 §5.5 要求更彻底——"失败也不上整面
    粉红卡"：状态由红色终点节点、原因行的颜色、底部「上一轮失败 · 可重试」三处
    说清就够了。一整块面色会把正文的边界吃掉，读起来像在报警。
    """
    sheet = _rendered_sheet()
    rule = sheet.split('QFrame#assistant-bubble[role="assistant"][state="failed"] {', 1)[1]
    rule = rule[:200]
    assert "background: transparent" in rule
    # 令牌已随整面色块一起删掉：它唯一的用途就是那张粉红卡，留着就是死令牌
    assert not hasattr(theme, "FAIL_SURFACE")
    assert "FAIL_SURFACE" not in theme.TOKENS
    reason = [decls for selector, decls in _blocks(sheet)
              if "assistant-conclusion" in selector and '[state="failed"]' in selector]
    assert reason, "失败态的原因行要有一条按失败态上色的规则"
    assert reason[0].get("color", "").upper() == PALETTE["FAIL_TEXT"]

    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.fail("模型服务说额度不够")
        assert bubble.state_tag is None
        assert "额度" in bubble.conclusion()
        # 失败重试只在 28px 运行态行出现一次；静息时不再多一条旧动作行。
        assert bubble.retry_button is bubble._retry_short
        assert bubble.retry_button.property("tone") == "primary"
        assert bubble.retry_button.height() == asst_cards.ACTION_ROW_HEIGHT == 28
        assert not bubble.action_row.isHidden()
        assert bubble.copy_button.graphicsEffect().opacity() == 0
    finally:
        bubble.deleteLater()


# --------------------------------------------------------------- 轻量操作行与徽标
def test_the_turn_header_is_only_steps_and_menu(tmp_path):
    """旧卡头和裸省略号不再生成，「N 步 ›」仍可展开和收起。"""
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
        assert bubble.head is None
        assert bubble.menu_button is None
        assert bubble.findChild(QWidget, "assistant-bubble-head") is None
        assert bubble.findChild(QWidget, "assistant-card-menu") is None
        assert bubble.findChild(QWidget, "assistant-role") is None
        assert bubble.findChild(QWidget, "assistant-bubble-state") is None
        assert bubble.elapsed_label.isHidden() is True, bubble.elapsed_label.text()
        toggle = bubble.steps.toggle
        assert bubble.steps.summary_text() == "2 步 ›"
        assert bubble.steps.isAncestorOf(toggle)
        assert toggle.isHidden() is False
        assert toggle.height() == asst_cards.ACTION_ROW_HEIGHT == 28, toggle.height()
        assert bubble.steps.collapsed()
        toggle.click()
        assert not bubble.steps.collapsed()
        toggle.click()
        assert bubble.steps.collapsed()
        menu = bubble.build_card_menu()
        try:
            labels = [action.text() for action in menu.actions() if not action.isSeparator()]
            assert labels == ["复制结论", "重试", "打开记录"], labels
        finally:
            menu.deleteLater()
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


def test_reopened_failure_with_no_real_tool_step_keeps_the_head_hidden():
    """落盘里只有一条失败标记时，重开也不该冒出「1 步 ›」的空操作行。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.set_state(asst_cards.STATE_FAILED)
        bubble.restore_steps(["失败：额度不够"])
        assert bubble.head is None
        assert bubble.menu_button is None
        assert bubble.steps.toggle.isHidden() is True
    finally:
        bubble.deleteLater()


def test_failed_turns_hide_the_generic_more_menu():
    """成功或失败都不生成旧卡头和裸省略号；步骤摘要仍可收起。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.finish("做完了")
        assert bubble.menu_button is None
        assert bubble.head is None
        toggle = bubble.steps.toggle
        assert toggle.isHidden() is True, "没有步骤也不占一条空操作行"

        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.finish("做完了")
        assert bubble.menu_button is None
        assert bubble.head is None
        assert toggle.isHidden() is False

        bubble.fail("额度不够")
        assert bubble.menu_button is None
        assert bubble.head is None
        assert toggle.isHidden() is False
        assert not bubble.steps.collapsed()
        toggle.click()
        assert bubble.steps.collapsed()
    finally:
        bubble.deleteLater()


def test_elapsed_time_stays_available_as_a_fact_without_being_shown_every_turn():
    """用时是**真实值**：运行中报"到现在"，终态钉成事实（H0-F10 修掉了"运行中返回空"）。"""
    clock = _Clock()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "跑着", clock=clock)
    try:
        assert bubble.elapsed_text() == "", "不到 1 秒不是一条事实（只是测量精度）"
        bubble.set_state(asst_cards.STATE_STREAMING)
        assert bubble.elapsed_text() == ""

        clock.now += 3.0
        assert bubble.elapsed_text() == "3 秒", "运行中要报到现在为止的真实用时"
        clock.now += 69.4
        assert bubble.elapsed_text() == "1 分 12 秒", bubble.elapsed_text()
        bubble.finish("做完了。")
        assert bubble.elapsed_text() == "1 分 12 秒", bubble.elapsed_text()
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

    clock = _Clock()
    short = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "", clock=clock)
    try:
        clock.now += 0.4
        short.finish("完了")
        assert short.elapsed_text() == ""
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
            assert panel.current_page() == "task_log"
        finally:
            menu.deleteLater()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b4_the_trust_badge_is_a_shield_on_a_28px_pill(tmp_path):
    """§3 免确认徽标：16px 盾形矢量图标 + 文字，药丸高 = 令牌 BADGE_HEIGHT（28）、半径取半高 14，宽档时使用失败红色。"""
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
    # 高度由 Python 侧 `setFixedHeight(theme.BADGE_HEIGHT)` 钉：QSS 的 min/max-height
    # 量的是**内容盒**，加 1px 描边会变成 24（实测），所以样式表里不许再写高度。
    assert "min-height" not in decls and "max-height" not in decls
    # 顶栏三枚状态徽标是同一族 28px 药丸，半径随之为半高 14（令牌 BADGE_RADIUS）。
    assert decls.get("border-radius") == f"{theme.BADGE_HEIGHT // 2}px", "药丸半径 = 药丸的半高"
    # 默认颜色（非宽档）使用 INK_MUTED；宽档（免确认执行）使用 **WARN**——更宽的权限档
    # 说的是"你要更少确认"，不是"出故障了"（2026-11-21 视觉清账）。
    wide_rule = [decls for selector, decls in _blocks(sheet)
                 if selector == "QPushButton#assistantExecTrustBadge[wide=\"true\"]"]
    assert wide_rule, "宽档徽标要有一条 QSS 规则"
    wide_decl = wide_rule[0]
    assert wide_decl.get("color", "").upper() == PALETTE["WARN_TEXT"], "宽档徽标是琥珀，不是故障红"
    assert wide_decl.get("background", "").upper() == PALETTE["WARN_BG"], "宽档背景应为警告浅底"
    assert wide_decl.get("border", "").upper().endswith(PALETTE["WARN_EDGE"]), "宽档边框应为警告边缘色"

    panel, _, cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        badge = panel.exec_trust_badge
        assert isinstance(badge, QWidget)
        # 默认徽标可见，但颜色是 INK_MUTED（非宽档）。宽档设置后变为 FAIL_TEXT。
        assert badge.height() == theme.BADGE_HEIGHT, "药丸高度 = 令牌 BADGE_HEIGHT"
        # 2026-11-23 收口（测试债）：徽标文字由**唯一词表**给出（`EXEC_TIER_LABELS` 经
        # `mode_chip.MODE_LABELS`/`mode_label`），这里不再硬编码某一档的旧词——词表换词
        # 是产品刻意的统一（旧「逐条确认」同时是写文件授权的一档，撞名），几何与盾形不变。
        default_mode = mode_chip.mode_of(cfg)
        assert badge.text() == mode_chip.mode_label(default_mode), (
            badge.text(), default_mode)
        assert badge.text() in set(mode_chip.MODE_LABELS.values()) | {
            mode_chip.MODE_CUSTOM_LABEL}, "徽标文字必须来自唯一词表"
        # 设为 Harness 宽档：host-auto + allow
        cfg.set("assistant_harness_engine", "pipe")
        cfg.set("assistant_harness_exec_tier", "host-auto")
        cfg.set("assistant_harness_approval", "allow")
        assert cfg.save() is True
        panel.refresh_status()
        _pump()
        assert not badge.isHidden()
        wide_mode = mode_chip.mode_of(cfg)
        assert mode_chip.mode_is_wide(wide_mode) is True, wide_mode
        assert badge.text() == mode_chip.mode_label(wide_mode), (badge.text(), wide_mode)
        assert badge.property("wide") is True, "宽档属性应为 True"
        assert badge.accessibleName() == (
            f"当前权限：{mode_chip.mode_label(wide_mode)}（点击更改）"), badge.accessibleName()
        assert badge.iconSize().width() == 16
        assert not badge.icon().isNull()
        # 验证宽档徽章样式应用到 QSS（已在上面检查），此处不赘述颜色和圆角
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


# ---------------------------------------------------------------- A4：长文与代码
#
# A4 的三条产品交付：
# 1. 围栏代码块自己带语言标签与复制按钮——复制保留围栏正文的原始行尾与空白；
# 2. 块高与实际排版出来的内容吻合（既不留一大片空白，也不裁掉最后一行），
#    超过 `CODE_MAX_ROWS` 行时块内滚动要能真的滚到最后一行；
# 3. 思考折叠标题不带字数，连"替换后长度"这条侧信道一起去掉，也不编造耗时。
#
# 语言标签来自**同一次**围栏解析（`_split_fences` 返回的那一段），渲染时不再扫第二遍。


def _a4_app():
    """共享的那个 QApplication（本文件不在模块级建实例）。"""
    from tests.test_assistant_panel import app as _app

    return _app


def _a4_pump_until(predicate, budget: float = 3.0) -> bool:
    import time as _time

    deadline = _time.monotonic() + budget
    while not predicate() and _time.monotonic() < deadline:
        _a4_app().processEvents()
        _time.sleep(0.005)
    return bool(predicate())


def _a4_bubble(text: str) -> "asst_cards.AssistantBubble":
    """按内容列宽度摆一个气泡（A1 的 700 档），返回几何已稳定的气泡。

    第一个语句就取共享 `QApplication`：本文件不在模块级建实例，**任何 QWidget 都要
    在它之后才创建**（否则 Qt 直接 abort，pytest 只留下一个没有 traceback 的死进程）。
    """
    application = _a4_app()
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, text)
    bubble.apply_available_width(700)
    bubble.resize(700, 1200)
    bubble.show()
    for _ in range(3):
        application.processEvents()
    return bubble


def _a4_dispose(bubble) -> None:
    bubble.hide()
    bubble.deleteLater()
    for _ in range(3):
        _a4_app().processEvents()


def _a4_code_lines(rows: int) -> str:
    return "\n".join(f"LINE_{index:03d} = move(name, exts)" for index in range(rows))


def _a4_doc_height(block) -> float:
    """排版器自己算出来的内容高度（`QTextDocument.documentSize()`），块高围着它转。"""
    return float(block.view.document().documentLayout().documentSize().height())


def _a4_shown_rows(block) -> int:
    rows = block.view.document().blockCount()
    return max(1, min(asst_cards.CODE_MAX_ROWS, rows))


def _a4_last_shown_line_bottom(block) -> float:
    """块里**看得见的最后一行**的底边（viewport 坐标）。"""
    from PySide6.QtGui import QTextCursor

    doc = block.view.document()
    cursor = QTextCursor(doc.findBlockByNumber(_a4_shown_rows(block) - 1))
    return float(block.view.cursorRect(cursor).bottom())


def _a4_assert_block_height_matches_content(block) -> None:
    """块高与内容吻合：不裁最后一行，下方空白不超过一行，滚动范围覆盖全文。"""
    view = block.view
    doc_h = _a4_doc_height(block)
    rows = view.document().blockCount()
    if rows <= asst_cards.CODE_MAX_ROWS:
        assert view.height() >= doc_h - 1.0, (
            f"{rows} 行的块装不下自己的文档：view={view.height()} doc={doc_h}")
        assert view.verticalScrollBar().maximum() == 0, (
            f"{rows} 行的块不该有纵向滚动，实际 {view.verticalScrollBar().maximum()}")
    else:
        expected = max(0, int(round(doc_h - view.viewport().height())))
        assert abs(view.verticalScrollBar().maximum() - expected) <= 1, (
            f"{rows} 行滚不到底：vmax={view.verticalScrollBar().maximum()} "
            f"doc={doc_h} viewport={view.viewport().height()}")
    bottom = _a4_last_shown_line_bottom(block)
    assert bottom <= view.viewport().height() + 0.5, (
        f"最后一行的底边 {bottom} 越过了 viewport {view.viewport().height()}")
    line_px = doc_h / max(1, rows)
    slack = view.viewport().height() - bottom
    assert slack <= line_px + 2, f"块底空白 {slack}px 超过一行（{line_px}px）"


def _a4_assert_copy_is_bytes_equal(block) -> None:
    """这些样本是以 LF 结尾且不含尾部空白的代码正文。"""
    assert _a4_app().platformName() == "offscreen"
    assert block.copy_button.isEnabled()
    clipboard = QGuiApplication.clipboard()
    try:
        QTest.mouseClick(block.copy_button, Qt.MouseButton.LeftButton)
        assert clipboard.text() == block.code() + "\n"
    finally:
        clipboard.clear()


@pytest.mark.parametrize(("eol", "body", "closed", "visible"), [
    ("\n", "\t中文🐟  \n\n", True, "\t中文🐟"),
    ("\r\n", "\t中文🐟\r\n  正文\t \r\n\r\n", True, "\t中文🐟\n  正文"),
    ("\n", "\t中文🐟  ", False, "\t中文🐟"),
    ("\n", "", True, ""),
    ("\r\n", " \t\r\n\r\n", True, ""),
    ("\n", "\t" + "中文🐟" * 180 + "  \n", True, "\t" + "中文🐟" * 180),
], ids=["lf", "crlf", "no-final-eol", "empty", "whitespace", "long-line"])
def test_code_copy_button_preserves_the_fenced_source(eol, body, closed, visible):
    application = _a4_app()
    assert application.platformName() == "offscreen"
    clipboard = application.clipboard()
    bubble = _a4_bubble(f"说明{eol}```text{eol}{body}" + ("```" if closed else ""))
    try:
        blocks = bubble.code_blocks()
        assert len(blocks) == 1
        block = blocks[0]
        assert block.view.toPlainText() == visible
        assert block.view.lineWrapMode() == type(block.view).LineWrapMode.NoWrap
        if len(body) > 500:
            assert block.view.horizontalScrollBar().isVisible()
            block.view.setLineWrapMode(type(block.view).LineWrapMode.WidgetWidth)
            application.processEvents()
            assert block.view.document().firstBlock().layout().lineCount() > 1
        clipboard.setText("synthetic clipboard sentinel")
        assert block.copy_button.isVisible() and block.copy_button.isEnabled()
        QTest.mouseClick(block.copy_button, Qt.MouseButton.LeftButton)
        assert clipboard.text() == body
    finally:
        clipboard.clear()
        _a4_dispose(bubble)


def test_code_selection_copy_preserves_source_endings_but_not_surrounding_text():
    application = _a4_app()
    assert application.platformName() == "offscreen"
    clipboard = application.clipboard()
    body = "\t中文🐟 \r\n  次行\t\n\n"
    bubble = _a4_bubble("说明\n```text\n" + body + "```\n结语")
    try:
        block, = bubble.code_blocks()
        view = block.view
        bubble.activateWindow()
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton)
        application.processEvents()
        assert application.focusWidget() is view
        clipboard.setText("synthetic clipboard sentinel")
        modifier = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(view, Qt.Key.Key_A, modifier)
        QTest.keyClick(view, Qt.Key.Key_C, modifier)
        assert clipboard.text() == body

        cursor = view.textCursor()
        cursor.setPosition(view.document().firstBlock().position() + 3)
        cursor.setPosition(view.document().lastBlock().position() + 3, cursor.MoveMode.KeepAnchor)
        view.setTextCursor(cursor)
        QTest.keyClick(view, Qt.Key.Key_C, modifier)
        assert clipboard.text() == "🐟 \r\n  次"
    finally:
        clipboard.clear()
        _a4_dispose(bubble)


def _a4_language_label_text(block) -> str:
    from PySide6.QtWidgets import QLabel

    label = block.findChild(QLabel, "assistant-code-lang")
    assert label is not None, "代码块里没有语言标签控件"
    return "" if label.isHidden() else label.text()


def _a4_list_reply() -> str:
    return (
        "归档结果如下：\n\n"
        "- 截图 12 张，已归入 `图片/截图`\n"
        "- 安装包 3 个，已归入 `下载/安装包`\n"
        "- 其余 4 个文件按扩展名保留\n\n"
        "```python\n" + _a4_code_lines(3) + "\n```\n\n"
        "上面就是全部规则。"
    )


def test_a4_a_list_reply_keeps_one_labelled_block_and_a_copy_button():
    """列表 + 一段 python：代码块只有一块，语言标签是真的，复制保留原文行尾。"""
    bubble = _a4_bubble(_a4_list_reply())
    try:
        blocks = bubble.code_blocks()
        assert len(blocks) == 1, blocks
        block = blocks[0]
        assert block.language() == "python"
        assert _a4_language_label_text(block) == "python"
        assert block.copy_button.text() == "复制"
        assert block.copy_button.accessibleName() == "复制这段代码"
        assert block.code() == _a4_code_lines(3)
        assert "```" not in block.code()
        _a4_assert_copy_is_bytes_equal(block)
        assert block.copy_button.text() == "已复制", "复制成功后只在原按钮上改一句话"
        _a4_assert_block_height_matches_content(block)
    finally:
        _a4_dispose(bubble)


def test_a4_a_long_path_line_stays_inside_the_block():
    """长路径：不折行、不撑破气泡，块高把横向滚动条也算进去（末行不许被裁）。"""
    long_path = "%USERPROFILE%\\AppData\\Local\\Temp\\" + "very-long-folder-" * 20
    reply = "目标路径：\n\n```text\n" + long_path + "\n```\n"
    bubble = _a4_bubble(reply)
    try:
        block = bubble.code_blocks()[0]
        assert block.language() == "text"
        assert block.code() == long_path
        assert block.view.lineWrapMode() == type(block.view).LineWrapMode.NoWrap
        assert bubble.surface.maximumWidth() <= asst_cards.ASSISTANT_MAX_WIDTH
        assert block.width() <= bubble.surface.width()
        # 一行三百多字符：横向滚动条会吃掉高度，块高必须已经算上它
        assert block.view.horizontalScrollBar().isVisible()
        _a4_assert_block_height_matches_content(block)
        _a4_assert_copy_is_bytes_equal(block)
    finally:
        _a4_dispose(bubble)


def test_a4_a_reply_that_starts_with_a_fence_keeps_its_segments_aligned():
    """纯代码开头：第一格就是代码块，语言标签照给；整条只有代码时占位是隐藏的。"""
    reply = "```js\n" + _a4_code_lines(4) + "\n```\n\n后面补一句说明。"
    bubble = _a4_bubble(reply)
    try:
        widgets = bubble._body_widgets
        assert isinstance(widgets[0], asst_cards.CodeBlock), [
            type(widget).__name__ for widget in widgets]
        block = bubble.code_blocks()[0]
        assert block.language() == "js"
        assert _a4_language_label_text(block) == "js"
        assert block.code() == _a4_code_lines(4)
        _a4_assert_block_height_matches_content(block)
        _a4_assert_copy_is_bytes_equal(block)
    finally:
        _a4_dispose(bubble)

    # 整条回答**只有**代码（没有正文段）：`body` 只是隐藏占位，不进配对表
    solo = _a4_bubble("```js\n" + _a4_code_lines(4) + "\n```")
    try:
        assert solo.body.isHidden()
        assert [type(widget).__name__ for widget in solo._body_widgets] == ["CodeBlock"]
        assert solo.code_blocks()[0].language() == "js"
        assert solo.code_blocks()[0].code() == _a4_code_lines(4)
        _a4_assert_block_height_matches_content(solo.code_blocks()[0])
    finally:
        _a4_dispose(solo)


def test_a4_an_unclosed_fence_shows_code_and_keeps_its_language():
    """流式未闭合围栏：先按现有解析把代码显示出来，语言用开围栏那一段。"""
    bubble = _a4_bubble("说明一下：\n\n```python\n")
    try:
        bubble.append_text(_a4_code_lines(2) + "\n")
        for _ in range(3):
            _a4_app().processEvents()
        blocks = bubble.code_blocks()
        assert len(blocks) == 1, blocks
        block = blocks[0]
        assert block.code() == _a4_code_lines(2)
        assert block.language() == "python"
        _a4_assert_copy_is_bytes_equal(block)
        _a4_assert_block_height_matches_content(block)
        # 围栏闭合后结构只变一次，块还是那一块、内容不丢
        bubble.append_text("```\n收尾一句。")
        for _ in range(3):
            _a4_app().processEvents()
        assert bubble.code_blocks()[0].code() == _a4_code_lines(2)
        assert bubble.code_blocks()[0].language() == "python"
    finally:
        _a4_dispose(bubble)


def test_a4_three_alternating_segments_keep_their_own_languages():
    """三段交替（文本/代码/文本/代码/文本）：两个块各带自己的语言，不串台。"""
    reply = (
        "先看 A：\n\n```python\n" + _a4_code_lines(2) + "\n```\n\n"
        "再看 B：\n\n```js\nconst a = 1;\nconst b = 2;\n```\n\n"
        "两者互不影响。"
    )
    bubble = _a4_bubble(reply)
    try:
        blocks = bubble.code_blocks()
        assert len(blocks) == 2, blocks
        assert [block.language() for block in blocks] == ["python", "js"]
        assert [_a4_language_label_text(block) for block in blocks] == ["python", "js"]
        assert blocks[0].code() == _a4_code_lines(2)
        assert blocks[1].code() == "const a = 1;\nconst b = 2;"
        for block in blocks:
            _a4_assert_copy_is_bytes_equal(block)
            _a4_assert_block_height_matches_content(block)
        kinds = [segment[0] for segment in bubble._segments()]
        assert kinds == ["text", "code", "text", "code", "text"], kinds
    finally:
        _a4_dispose(bubble)


def test_a4_the_sixteen_row_boundary_matches_the_document_height():
    """16 行边界：16 行整块装下（无滚动），17 行起块内滚动要能滚到最后一行。"""
    for rows in (asst_cards.CODE_MAX_ROWS - 1, asst_cards.CODE_MAX_ROWS,
                 asst_cards.CODE_MAX_ROWS + 1, asst_cards.CODE_MAX_ROWS + 34):
        reply = "示例：\n\n```python\n" + _a4_code_lines(rows) + "\n```\n"
        bubble = _a4_bubble(reply)
        try:
            block = bubble.code_blocks()[0]
            assert block.view.document().blockCount() == rows
            _a4_assert_block_height_matches_content(block)
            if rows > asst_cards.CODE_MAX_ROWS:
                # 多出来的行必须真的能滚到（旧写法把范围算成"块数"，滚不到底）
                assert block.view.verticalScrollBar().maximum() > 0
        finally:
            _a4_dispose(bubble)


def test_a4_a_fence_without_a_language_shows_no_fake_name():
    """没有语言标记的围栏不显示假语言名（宁可空着，也不写 "text"/"code"）。"""
    reply = "纯代码：\n\n```\n" + _a4_code_lines(2) + "\n```\n"
    bubble = _a4_bubble(reply)
    try:
        block = bubble.code_blocks()[0]
        assert block.language() == ""
        assert _a4_language_label_text(block) == ""
        _a4_assert_copy_is_bytes_equal(block)
        _a4_assert_block_height_matches_content(block)
    finally:
        _a4_dispose(bubble)


def test_a4_the_thinking_title_reports_no_length_and_no_fabricated_duration():
    """思考标题不带字数、不带耗时，也不留"替换后长度"这条侧信道。"""
    from pet.chat.activity_view import THOUGHT_CREDENTIAL_REDACTED

    def _title_for(reasoning: str) -> str:
        bubble = _a4_bubble("")
        try:
            bubble.thinking.append_reasoning(reasoning)
            assert _a4_pump_until(lambda: bool(bubble.thinking.toggle.text()))
            return bubble.thinking.toggle.text()
        finally:
            _a4_dispose(bubble)

    short = _title_for("想。")
    long = _title_for("想。" * 400)
    # 同一句话、两种长度：标题逐字节相同——长度侧信道已经断掉
    assert short == long, (short, long)

    for title in (short, long):
        assert "字" not in title, f"标题还在报字数：{title}"
        assert "秒" not in title, f"标题编造了耗时：{title}"
        assert not re.search(r"\d", title), f"标题里还有数字（字数/秒数/长度）：{title}"

    # 凭据被换成固定提示后，标题同样不带长度，也不把替换文案抄一遍
    redacted = _title_for("用户的 key 是 sk-ant-api03-QWERTYuiop1234567890asdf，先别用")
    assert THOUGHT_CREDENTIAL_REDACTED not in redacted
    assert "字" not in redacted and "秒" not in redacted
    assert not re.search(r"\d", redacted), redacted


def test_a4_the_shared_thinking_panel_still_reports_length_by_default():
    """共享接缝默认行为不变：不传新参数时仍然报「（N 字）」——聊天窗走的就是这条。"""
    from PySide6.QtWidgets import QVBoxLayout

    from pet.chat.activity_view import (
        THINKING_DONE_TITLE_TEXT,
        THINKING_TITLE_TEXT,
        ThinkingPanel,
    )

    host = QWidget()
    try:
        layout = QVBoxLayout(host)
        panel = ThinkingPanel(host, layout)
        panel.append_reasoning("我先读一下目录。")
        text = "我先读一下目录。"
        assert _a4_pump_until(lambda: THINKING_TITLE_TEXT in panel.toggle.text())
        assert f"（{len(text)} 字）" in panel.toggle.text(), panel.toggle.text()
        panel.finish()
        assert _a4_pump_until(lambda: THINKING_DONE_TITLE_TEXT in panel.toggle.text())
        assert f"（{len(text)} 字）" in panel.toggle.text(), panel.toggle.text()
    finally:
        host.deleteLater()
        for _ in range(3):
            _a4_app().processEvents()


# ---------------------------------------------------- A7 减少动画：决定的机器守卫
#: A7 的结论是**本批不新增「减少动画」偏好键**：动手前全仓扫过
#: `reduce.?motion|prefers.?reduced|减少动画|reduced_motion`（`*.py` / `*.qss` / `*.toml` /
#: `*.json`），`pet/` 内**零读取点**，配置里也没有这个键。按"缺偏好键就不许发明一个"的
#: 硬约束，两枚视觉 timer 的默认行为保持原样（转圈 90ms、脉冲 600ms）。
#:
#: 但"不加键"不等于"以后可以随便加"。下面这条守卫钉住的是**接线的责任**：哪天真的加了
#: 减少动画键，两个消费点（`panel._sync_spin_timer` 的转圈与 `StepBar._sync_pulse` 的脉冲）
#: 必须同时认它——只加键不接线，等于给用户一个按了没反应的开关。
_REDUCE_MOTION_KEY = re.compile(
    r"[\"']((?:reduce|disable|no|less)[a-z_]*(?:motion|animation)[a-z_]*|"
    r"(?:motion|animation)[a-z_]*(?:reduced|off|disabled))[\"']",
    re.I,
)


def _reduce_motion_keys_in_config() -> set[str]:
    source = (ROOT / "pet" / "config.py").read_text(encoding="utf-8")
    return {match.group(1) for match in _REDUCE_MOTION_KEY.finditer(source)}


def test_a7_visual_timers_stay_ungated_until_a_reduce_motion_key_exists():
    """没有减少动画键时，两枚视觉 timer 都不许偷偷读一个"大概是它"的变量。

    这条不是"别加键"，是"加了键要一起接线"：一旦 `pet/config.py` 里出现减少动画键，
    本用例立刻变红，提示把两个消费点补上——这正是 A7 推迟掉的那部分工作。
    """
    keys = _reduce_motion_keys_in_config()
    if not keys:
        # 现状：没有键。此时任何"猜测式"读取都是凭空发明一个偏好，A7 明令不做。
        for module, attribute in (
            ("pet/assistant/panel.py", "_sync_spin_timer"),
            ("pet/assistant/cards.py", "_sync_pulse"),
        ):
            source = (ROOT / module).read_text(encoding="utf-8")
            assert "_REDUCE" not in source and "reduce_motion" not in source, (
                f"{module} 里出现了减少动画的读取，但配置里没有这个键")
        return
    # 键已经存在：两个消费点必须都读它（否则用户按了开关什么都没有发生）。
    missing = []
    for module in ("pet/assistant/panel.py", "pet/assistant/cards.py"):
        source = (ROOT / module).read_text(encoding="utf-8")
        if not any(key in source for key in keys):
            missing.append(module)
    assert not missing, (
        f"配置里已经有减少动画键 {sorted(keys)}，但这些模块还没认它：{missing}。"
        "视觉 timer 的停表点只有两处：`panel._sync_spin_timer`（会话行转圈）与 "
        "`cards.StepBar._sync_pulse`（步骤脉冲）。"
    )


def test_a7_motion_ms_is_the_single_zero_floor_duration_seam(monkeypatch):
    """`motion_ms` 的**时长接缝**：负数/0 都收到 0，正数原样。

    2026-10-31（ops5.5 UI 评审 P1）起它同时是**系统「减少动画」的读取点**：平台报告
    "一个 UI 动画都不做"时返回 0（见下面两条）。所以这条先把平台判据钉成"允许动画"，
    再验时长换算本身——否则在关掉动画的机器（或 offscreen 平台）上这条会因为
    "平台说不做动画"而红，那是另一件事。

    真实读者包括 `panel._sync_spin_timer`、`cards.StepBar._sync_pulse`、
    `motion.fade_in` 与 2026-12 新增的 `impression.ImpressionClock`
    （`rg -n "motion_ms" pet/` 可复现）。这条只负责"入口本身是对的"，
    "接了之后真的会停"由 `tests/test_assistant_motion.py` 逐条钉住。
    """
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    assert theme.motion_ms() == theme.MOTION_MS
    assert theme.motion_ms(0) == 0
    assert theme.motion_ms(-40) == 0
    assert theme.motion_ms(120) == 120
    assert theme.MOTION_MS > 0


def test_ui4_motion_ms_returns_zero_while_the_system_asks_for_less_motion(monkeypatch):
    """系统"减少动画"开着时 `motion_ms` 返回 0（动效直接落终态，不是变快）。"""
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: False)
    assert theme.motion_ms() == 0
    assert theme.motion_ms(220) == 0
    assert theme.motion_ms(0) == 0


def test_ui4_the_reduce_motion_probe_reads_the_platform_effect_flags():
    """判据读的是 Qt 的公开能力（`QApplication.isEffectEnabled`），不是自造开关。

    `QStyleHints` 没有"减少动画"这一项（Qt 6.11 实测：只有 `useHoverEffects`），
    `QGuiApplication` 也没有 `reducedMotion()`；平台侧对得上的公开读取点就是
    `QApplication.isEffectEnabled(Qt::UIEffect)`——Windows 上它读的正是
    「辅助功能 › 视觉效果 › 动画效果」那组系统设置。这条钉住两件事：
    ① 判据**真的去问 Qt**（与同一时刻的 Qt 返回值逐位一致）；
    ② 判据只问动画类特效（combo / menu / tooltip 的展开动画），不问 tooltip 的淡入
       淡出：那种与"屏幕上有没有东西在动"不是一回事，拿它当判据会把只是关了淡出效果
       的用户也变成零动效。"没有 QApplication 时不假装系统关了动画"是另一条用例。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    effects = theme.MOTION_EFFECTS
    assert effects, "判据一个特效都不问，等于没接"
    for effect in effects:
        assert isinstance(effect, Qt.UIEffect), effect
    assert Qt.UIEffect.UI_FadeTooltip not in effects
    expected = any(bool(QApplication.isEffectEnabled(effect)) for effect in effects)
    got = theme.system_animations_enabled()
    assert got is expected, (got, expected)
    assert isinstance(got, bool)


def test_ui4_the_reduce_motion_probe_without_a_qapplication_keeps_animations(monkeypatch):
    """没有 QApplication 时（纯函数调用方）**不假装**系统关了动画。

    探针不可用一律按"允许动画"处理：`motion_ms` 是个谁都不该被它悄悄改观的入口，
    拿不到平台答案就保持改前的行为。
    """
    import types

    monkeypatch.setattr(
        theme, "QGuiApplication", types.SimpleNamespace(instance=lambda: None))
    assert theme.system_animations_enabled() is True
    assert theme.motion_ms(120) == 120


def test_ui4_the_card_popup_menu_uses_the_shared_menu_rule():
    """卡片 `⋯` 菜单不许退回系统原生外观（评审 P2）。

    `cards.AssistantBubble.build_card_menu` 给 `QMenu` 起的 objectName 是
    `assistant-card-menu-popup`，而 QSS 里曾经只有另一个菜单的规则 ——
    于是同一个面板里两个菜单一个是我们画的、一个是 Windows 原生的。这条把两个端点
    一起钉住：`cards.py` 里仍然是那个 objectName，QSS 里必须有它的规则，且**与细头
    那颗工作区按钮的浮层同一份声明**（同一个面板里的菜单只能有一套外观）。

    2026-11-01 结构回接：顶栏「更多」撤掉，共用规则的那个搭档换成
    `QMenu#assistant-workspace-menu`（工作区路径浮层）。
    """
    cards_source = (ROOT / "pet" / "assistant" / "cards.py").read_text(encoding="utf-8")
    assert 'setObjectName("assistant-card-menu-popup")' in cards_source, (
        "cards.py 换了 objectName，QSS 的选择器要跟着改（本文件不归本批改，改就同步）")

    def decls(selector: str) -> dict[str, str]:
        """选择器组（逗号分隔）合并后的声明，QSS 语义：后者胜。"""
        merged: dict[str, str] = {}
        for name, block in _blocks(_rendered_sheet()):
            if selector in [part.strip() for part in name.split(",")]:
                merged.update(block)
        return merged

    for suffix in ("", "::item", "::item:selected"):
        popup = decls(f"QMenu#assistant-card-menu-popup{suffix}")
        more = decls(f"QMenu#assistant-workspace-menu{suffix}")
        assert popup, f"QSS 里没有 QMenu#assistant-card-menu-popup{suffix} 的规则"
        assert more, f"QMenu#assistant-workspace-menu{suffix} 的规则不见了"
        assert popup == more, (suffix, popup, more)


# ------------------------------------- UI 打磨二轮：两页之间的节奏一致性
# 设置页与任务记录页是两个文件、两批人写的，但它们在同一个面板里挨着看。这一条把
# "两页看起来是同一套东西"里**能机器判**的那几条钉住：
#
# 1. 分组标题同一个字重（600）——组标题不是正文，两页不许一页粗一页细；
# 2. 说明文字同一档颜色（`INK_MUTED`）——"次要文字"是同一个角色，不许某页自己调色；
# 3. 间距令牌都在 4 栅格上（设计规格 §11.3 只取 4/8/12/16/24/32/48）；
# 4. **令牌与 QSS 同值**：任务记录的行高真正的主人是 QSS 的 `min-height`（它在 polish
#    时覆盖 `setMinimumHeight`），两处不同值就是这个令牌在撒谎。


def _ui2_decls(selector: str) -> dict[str, str]:
    """某个选择器在**上屏**样式表里的声明（同选择器出现多次时按 QSS 语义后者胜）。"""
    merged: dict[str, str] = {}
    for name, decls in _blocks(_rendered_sheet()):
        if name == selector:
            merged.update(decls)
    return merged


def test_ui2_the_two_auxiliary_pages_share_one_rhythm(tmp_path):
    """两个辅助页共用的节奏：说明颜色档、间距栅格、行高令牌、组标题字重。"""
    from PySide6.QtGui import QFont

    from pet.assistant import settings as settings_mod
    from pet.assistant import task_log as task_log_mod
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.task_log import TaskLogDrawer
    from pet.config import Config

    # 1. 说明文字只用一档次要色（`INK_MUTED`）：两页的说明 / 细节 / 元信息都在里面
    muted = PALETTE["INK_MUTED"]
    for selector in (
        "QLabel#settingHint",
        "QLabel#settingDetail",
        "QLabel#assistant-page-summary",
        "QLabel#assistantTaskLogTime",
        "QLabel#assistantTaskLogDetail",
        "QLabel#assistantTaskLogDuration",
        "QLabel#assistantTaskLogEmpty",
    ):
        decls = _ui2_decls(selector)
        assert decls.get("color") == muted, (selector, decls.get("color"))

    # 2. 间距令牌全在 4 栅格上。B3 之后这些常量住在两处：行/组/页的几何在
    #    `pet.assistant.settings_rows`、页边距与行高在 `theme`（规格 §7.1 把"常量搬走"
    #    这件事点名了），`settings.py` 里只剩页面自己用的那两个。
    from pet.assistant import settings_rows, theme

    tokens = {
        "theme.SETTINGS_PAGE_PAD": theme.SETTINGS_PAGE_PAD,
        "theme.SETTINGS_ROW_MIN_H": theme.SETTINGS_ROW_MIN_H,
        "theme.SETTINGS_ROW_PAD_Y": theme.SETTINGS_ROW_PAD_Y,
        "theme.SETTINGS_GROUP_GAP": theme.SETTINGS_GROUP_GAP,
        "settings_rows.GROUP_PAD_X": settings_rows.GROUP_PAD_X,
        "settings_rows.GROUP_PAD_Y": settings_rows.GROUP_PAD_Y,
        "settings_rows.ROW_SEPARATOR_INSET": settings_rows.ROW_SEPARATOR_INSET,
        "settings_rows.GROUP_TITLE_GAP": settings_rows.GROUP_TITLE_GAP,
        "settings_rows.ROW_COLUMN_GAP": settings_rows.ROW_COLUMN_GAP,
        "settings_rows.ROW_TITLE_GAP": settings_rows.ROW_TITLE_GAP,
        "settings_rows.DETAIL_GAP": settings_rows.DETAIL_GAP,
        "settings_rows.DISCLOSURE_SIZE": settings_rows.DISCLOSURE_SIZE,
    }
    for name, value in tokens.items():
        assert isinstance(value, int), (name, value)
        assert value % 4 == 0, (name, value)
    for name in ("TASK_ROW_HEIGHT", "TASK_ROW_PAD_X", "LIST_GAP",
                 "DAY_GAP", "DAY_HEADER_INDENT", "ROW_INNER_GAP", "EMPTY_SPACING"):
        value = getattr(task_log_mod, name, None)
        assert isinstance(value, int), ("task_log." + name, value)
        assert value % 4 == 0, ("task_log." + name, value)

    # 行内**纵向**内边距是行高的余数，不是一条可以自由挑的间距：QSS 把行高下限定死
    # 44、行内容 33（真机字族），44 − 33 = 11 分不成两个整数——取 6 让真机行高 45、
    # 不压字。所以它不参与栅格判据，改由这条更强的判据兜住：**不许压字**。
    # 2026-11-21 设置批：记录行 44 → 48，与设置行同一档（`theme.SETTINGS_ROW_MIN_H`）
    assert task_log_mod.TASK_ROW_HEIGHT == theme.SETTINGS_ROW_MIN_H, (
        "与 QSS 的 min-height 同值，见下一条")

    # 3. 行高令牌 == QSS 真值（QSS 的 `min-height` 才是所有者）
    decls = _ui2_decls("QFrame#assistantTaskLogRow")
    assert decls.get("min-height") == f"{task_log_mod.TASK_ROW_HEIGHT}px", (
        decls.get("min-height"), task_log_mod.TASK_ROW_HEIGHT)
    # 节距 = 行高 + 行间距，且行高由 QSS 下限与字体度量决定（不是可调栅格值，理由见
    # `pet/assistant/task_log.py` 的令牌注释与 s6 里的 `test_ui2_the_row_pitch_*`）
    assert task_log_mod.DAY_GAP > task_log_mod.LIST_GAP

    # 4. 两页的"组标题"是同一个字重（600）。字号可以差一档（设置页是组标题 15，
    #    记录页是日期标记 12），但粗细不许一页一档。
    cfg = Config(base=tmp_path)
    settings_drawer = AssistantSettingsDrawer(cfg)
    task_drawer = TaskLogDrawer(cfg)
    try:
        zone_weight = settings_drawer.sections[0].title_label.font().weight()
        assert zone_weight == QFont.Weight.DemiBold, zone_weight
        # 日期组头是池子里的控件：造一条任务让它真的建出来
        from datetime import datetime

        from pet.assistant import task_log as task_log_mod2
        from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

        now = datetime.now().astimezone()
        tasks = (TimelineTask(
            kind="turn", started=now, title="整理下载",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=3.0),)),)
        original = task_log_mod2.load_day
        task_log_mod2.load_day = lambda *a, **k: TimelineDay(day=now.date(), tasks=tasks)
        try:
            task_drawer.refresh(now=now)
        finally:
            task_log_mod2.load_day = original
        header = task_drawer._header_widgets[0]
        assert header.font().weight() == QFont.Weight.DemiBold, header.font().weight()
        assert header.font().weight() == zone_weight, "两页的分组标题字重必须同一档"
    finally:
        settings_drawer.deleteLater()
        task_drawer.deleteLater()


# --------------------------------------------- UI 令牌六条（QSS 那一批，2026-10-31）
# 上一批（`PR-REPORT-ASSISTANT-UI-POLISH2-2026-10-31.md` §4.3）把"差亿点意思"量成了
# 数字，但六条修法都在 QSS 里、当时被禁改。这一节逐条把它钉住：
#
# 1. 组标题 13 → 15px，与行标题（`#settingLabel` 13px）拉开一档；
# 2. 「高级」展开钮的左内边距 8 → 1，让它的文字回到组标题那条左轴；
# 3. 行悬停底色 `__HOVER__`（Δ14/255）→ `__PRIMARY_SOFT__`（Δ22/255）；
# 4. 行焦点**加底色**，细线只做边界；
# 5. `min-height` 与 `TASK_ROW_HEIGHT` 谁是真值，写明；
# 6. `#assistantTaskLogEmpty` 是空态的**说明**行（不是标题），写明。
#
# 第 1、2 条的"上屏"读数必须在 `QT_QPA_PLATFORM=windows` 上复量（offscreen 的字族
# 不同）；这里钉的是**与平台无关**的那一半：声明值、控件间关系、绘制路径取值。


def _ui3_comment_before(anchor: str) -> str:
    """样式表里 `anchor` 那条规则**头顶那一段注释**（QSS 没有"注释挂在规则上"的概念，
    只能按文本位置取；注释块本身不跨过另一条规则）。"""
    template = _template()
    index = template.index(anchor)
    head = template.rfind("/*", 0, index)
    return template[head:index]


def test_ui3_the_group_title_reads_one_size_above_the_row_title():
    """第 1 条：组标题 15px，行标题仍 13px —— 分组标题必须比行标题大**一档**。

    改前两者同为 13px（`QLabel#assistant-card-title` 与 `#settingLabel`），上一批
    只能靠分组线表达层级（POLISH2 §3.3「组标题仍是 13/600，与行标题同字号同字重」）。
    字号归 QSS，这一条同时钉住"高级展开钮不许掉队"：它是高级一层的组标题
    （`settings._Card(titled=False)`，那个组的名字就是这枚钮），比别的组标题小一档
    就等于凭空多出一个层级。
    """
    title = _ui2_decls("QLabel#assistant-card-title")
    assert title.get("font-size") == f"{theme.GROUP_TITLE_PX}px", title.get("font-size")
    assert theme.HEADER_TITLE_PX == 18, theme.HEADER_TITLE_PX
    row_title = _ui2_decls("QLabel#settingLabel")
    assert row_title.get("font-size") == f"{theme.RAIL_TITLE_PX}px", row_title.get("font-size")
    assert theme.HEADER_TITLE_PX > theme.RAIL_TITLE_PX
    toggle = _ui2_decls("QPushButton#assistantAdvancedToggle")
    assert toggle.get("font-size") == title["font-size"], (
        "「高级」是高级一层的组标题，字号不许和别的组标题不同档")


def test_ui3_every_group_title_starts_on_the_same_left_axis(tmp_path):
    """第 2 条（B3 改写）：三个组标题与组内行标题共用同一条左轴。

    原文钉的是「高级」那枚展开钮的 `padding-left`（它比别的组标题右缩 9px）。B3 把「更多」
    折叠层整条删掉之后，页里再没有"用按钮冒充组标题"的东西——判据换成更直接的一条：
    **所有组标题与所有行标题起于同一个 x**（组面内距 `GROUP_PAD_X` 那一格）。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump()
        panel.open_settings()
        _pump()
        drawer = panel.settings_drawer
        assert not hasattr(drawer, "advanced_toggle"), "「更多」折叠层已删除（§2.6 #33）"
        drawer.groups[2].set_detail_open(True)
        _pump()
        labels = [group.title_label for group in drawer.groups]
        for group in drawer.groups:
            for row in group.rows:
                labels.append(row.title_label)
        lefts = {label.mapTo(drawer, label.rect().topLeft()).x() for label in labels}
        assert len(lefts) == 1, f"组标题/行标题不在同一条左轴上：{sorted(lefts)}"
    finally:
        panel.close()
        panel.deleteLater()
        _pump()


def _ui3_row_host():
    """一条真实行壳挂在**上屏样式表**下（隔离宿主：只量 QSS 的绘制，不建整个面板）。"""
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

    from pet.assistant import task_log as task_log_mod

    _app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.setObjectName("assistant-shell")
    host.setStyleSheet(theme.stylesheet(None))
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    row = task_log_mod._TaskRow()
    layout.addWidget(row)
    host.resize(700, 120)
    host.show()
    for _ in range(8):
        _app.processEvents()
    return host, row


def _ui3_row_pixel(row) -> tuple[int, int, int, int]:
    """行内**只有底色**的那一点（避开圆角、文字与 `⋯` 槽位）的实见像素。"""
    image = row.grab().toImage()
    color = image.pixelColor(max(1, row.width() - 12), row.height() // 2)
    return color.red(), color.green(), color.blue(), color.alpha()


def test_ui3_the_row_hover_is_the_surface_wash_not_the_selection_wash():
    """第 3 条（2026-11-21 设置批改写）：悬停是**表面洗色**，不是选中洗色。

    旧口径曾把记录行的悬停升到 `PRIMARY_SOFT`（Δ24/255），理由是 8% 的墨色压在白底上
    几乎看不见；代价是"悬停"和"选中/当前行"共用一支颜色，一页里两种含义分不开。现在
    悬停走 `__SURFACE_HOVER__`（设置页导航、记录行、`⋯` 共用同一档），选中仍归
    `PRIMARY_SOFT`（设置页导航当前项）。
    """
    wash = PALETTE["SURFACE_HOVER"]
    decls = _ui2_decls("QFrame#assistantTaskLogRow:hover")
    assert decls.get("background") == wash, decls.get("background")
    assert wash != PALETTE["PRIMARY_SOFT"], "悬停与选中不许共用一支颜色"

    host, row = _ui3_row_host()
    try:
        from PySide6.QtCore import Qt

        row.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        row.update()
        for _ in range(4):
            QGuiApplication.instance().processEvents()
        # 2026-12-20 女仆蓝白：悬停洗色从暖阶 #F5F4F0 落到冷阶 #F5F1EA。
        assert _ui3_row_pixel(row) == (245, 241, 234, 255), _ui3_row_pixel(row)
    finally:
        host.close()
        host.deleteLater()


def test_ui3_the_focused_row_carries_a_background_under_its_ring():
    """第 4 条：焦点行**要有底色**，1px 主色线只做边界。

    改前 `QFrame#assistantTaskLogRow:focus` 只有 `border: 1px solid __PRIMARY__` ——
    它是整页最重的一笔，而行本身既无底色也无描边，于是"当前行"只有一个框、没有块。
    """
    wash = PALETTE["SURFACE_HOVER"]
    decls = _ui2_decls("QFrame#assistantTaskLogRow:focus")
    assert decls.get("background") == wash, decls.get("background")
    assert decls.get("border") == f"1px solid {PALETTE['PRIMARY']}", decls.get("border")
    # 常态行仍然是"无瓦片底色"（§3）：底色只属于悬停态与焦点态
    base = _ui2_decls("QFrame#assistantTaskLogRow")
    assert base.get("background") == "transparent", base.get("background")


def test_ui3_the_row_min_height_owner_is_declared_in_the_qss():
    """第 5 条：`min-height` 与 `TASK_ROW_HEIGHT` **谁是真值**要写清，不许两边各说一套。

    Qt 在 polish 时用 QSS 的 `min-height` 覆盖 `setMinimumHeight()`（实测：代码设 48、
    `minimumHeight()` 读到 44），所以真值是 QSS 这一侧；`task_log.TASK_ROW_HEIGHT`
    只是与它同值的读数令牌，任何一侧单独改都会让另一侧变成假话。
    """
    from pet.assistant import task_log as task_log_mod

    comment = _ui3_comment_before("QFrame#assistantTaskLogRow {")
    assert "真值" in comment, comment
    assert "TASK_ROW_HEIGHT" in comment, comment
    assert "min-height" in comment, comment
    decls = _ui2_decls("QFrame#assistantTaskLogRow")
    assert decls.get("min-height") == f"{task_log_mod.TASK_ROW_HEIGHT}px", (
        decls.get("min-height"), task_log_mod.TASK_ROW_HEIGHT)


def test_ui3_the_empty_state_names_the_description_and_the_title(tmp_path):
    """第 6 条：`#assistantTaskLogEmpty` 是空态的**说明**行，标题是另一枚规则。

    空态从 A5 尾巴二起是"标题 + 说明"两层：标题复用面板本体那枚
    `#assistant-empty-title`（`INK`、字号由 `task_log.EMPTY_TITLE_PX` 给），
    说明沿用 `#assistantTaskLogEmpty`（13px `INK_MUTED`）。两个 objectName 必须
    各归其位——把说明行当标题读，就是把 13px 灰字当层级用。
    """
    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.config import Config

    comment = _ui3_comment_before("QLabel#assistantTaskLogEmpty {")
    assert "说明" in comment, comment
    assert "assistant-empty-title" in comment or "assistantTaskLogEmptyTitle" in comment

    description = _ui2_decls("QLabel#assistantTaskLogEmpty")
    assert description.get("color") == PALETTE["INK_MUTED"], description.get("color")
    assert description.get("font-size") == "14px", description.get("font-size")
    title = _ui2_decls("QLabel#assistant-empty-title")
    assert title.get("color", "").upper() == theme.INK.upper(), title.get("color")

    drawer = TaskLogDrawer(Config(base=tmp_path))
    try:
        assert drawer.empty_label.objectName() == "assistantTaskLogEmpty"
        assert drawer.empty_title.objectName() == "assistant-empty-title"
        assert drawer.empty_label.text() != drawer.empty_title.text()
        assert (drawer.empty_title.font().pixelSize()
                == task_log_mod.EMPTY_TITLE_PX), drawer.empty_title.font().pixelSize()
        assert (drawer.empty_label.font().pixelSize()
                < drawer.empty_title.font().pixelSize())
    finally:
        drawer.deleteLater()


def test_ui4_the_high_risk_group_header_keeps_red_for_the_shield_only():
    """「高风险」组：红盾打头，**组名与说明都不是红的**（红盾语义 ≠ 整组飘红）。

    设计稿 §9.2 要求"用红色盾图标和清晰后果说明"，不是"把整组文字刷成红色"。
    这条钉 QSS 侧：组名仍是 `INK`/600（与其它组同一档），说明行是 `INK_MUTED`/12，
    红色留给那枚画出来的盾（它是 pixmap，不读 QSS 颜色）。
    """

    def decls(selector: str) -> dict[str, str]:
        merged: dict[str, str] = {}
        for name, block in _blocks(_rendered_sheet()):
            if selector in [part.strip() for part in name.split(",")]:
                merged.update(block)
        return merged

    title = decls("QLabel#assistant-card-title")
    assert title["color"] == PALETTE["INK"], title
    assert title["font-size"] == "16px", title
    note = decls("QLabel#assistant-risk-note")
    assert note, "高风险组头的说明行没有 QSS 规则"
    assert note["color"] == PALETTE["INK_MUTED"], note
    assert note["font-size"] == "13px", note
    # 说明行不许用失败红（唯一的红是那枚盾）
    assert PALETTE["FAIL_TEXT"] not in note["color"].upper(), note


def test_d33_the_state_row_carries_weight_and_its_action_is_a_pill():
    """D3.3 第 5 / 2 条：状态行是界面里最弱的一行，得给它权重；动作位要有形状。

    评审原话（`d33-ui-review.md` 第三节 5、第二节 2）："承载最重要信息，却是界面里最弱
    的一行"、"底栏那句点不动"。所以这里钉两件事：

    1. `QLabel#assistant-state` 升到 13/600、常态用墨色（不再是 12px 常规灰字）；
    2. 状态行的动作位是一条**描边药丸**（有边框、12px 字、主色深字），而只读读数
       （用量/压缩）没有边框——形状本身说明"这个能点"。
    """
    from pet.assistant import theme as theme_mod

    sheet = _rendered_sheet()
    state = [decls for selector, decls in _blocks(sheet)
             if selector.strip() == "QLabel#assistant-state"]
    assert state, "状态行没有 QSS 规则"
    assert state[0].get("font-size") == "14px", state[0]
    assert state[0].get("font-weight") == "600", state[0]
    assert state[0].get("color", "").upper() == PALETTE["INK"], state[0]

    action = [decls for selector, decls in _blocks(sheet)
              if selector.strip() == "QPushButton#assistant-state-action"]
    assert action, "状态行的重试按钮没有 QSS 规则（它必须看起来能点）"
    assert action[0].get("border", "").startswith("1px solid"), action[0]
    assert action[0].get("border-radius") == f"{theme_mod.RADIUS_FIELD}px", action[0]
    assert action[0].get("color", "").upper() == PALETTE["PRIMARY_DEEP"], action[0]
    # 对比度：深主蓝压在自持白底上（这一对已在 TEXT_PAIRS 登记，这里直接复算一次）
    assert theme_mod.contrast_ratio(theme_mod.PRIMARY_DEEP, theme_mod.SURFACE) >= 4.5


# ------------------------------------------- D4.5-C3 批 A：#2 核对卡的样式面
#: `reconcile_card.ReconcileCard` 设的 8 个 objectName（全部，按出现顺序）。
#: 这张卡是面板里唯一一处「上一次调用到底有没有动外面的世界」的判断面，却曾经是
#: 唯一零 QSS 的组件：无底、无边、无圆角，两枚按钮退回系统默认（2026-11-14 C3
#: UI 评审 P5：8 条规则逐条 grep 命中数全为 0）。
RECONCILE_OBJECT_NAMES = (
    "assistant-reconcile",
    "assistant-reconcile-title",
    "assistant-reconcile-detail",
    "assistant-reconcile-item",
    "assistant-reconcile-choice",
    "assistant-reconcile-note",
    "assistant-reconcile-confirm",
    "assistant-reconcile-dismiss",
)


def test_the_reconcile_card_has_a_rule_for_every_object_name():
    """守卫：8 个 objectName 在样式表里各自至少命中一次。

    它们是纯字符串（`setObjectName`），没有类型引用兜着，所以「重构时整条规则被删掉」
    是零成本事故——这批改动之前它们就全是 0（`assistant-reconcile` 在这份样式表里
    一次都没出现过）。色值档本身（核对卡用 PRIMARY_SOFT 底而不是 WARN 底、确认键与
    发送键同族）是设计决定，由样式表旁的注释与评审证据承担，不在这里复算。
    """
    selectors = [" ".join(selector.split()) for selector, _ in _blocks(_rendered_sheet())]
    missing = []
    for name in RECONCILE_OBJECT_NAMES:
        # `#assistant-reconcile` 是 `#assistant-reconcile-title` 的前缀，所以按
        # 「后面不再接 `-` 或标识符字符」判精确命中，否则一条 -title 就能冒充整张卡。
        pattern = re.compile(rf"#{re.escape(name)}(?![\w-])")
        if not any(pattern.search(selector) for selector in selectors):
            missing.append(name)
    assert not missing, f"核对卡这些 objectName 没有 QSS 规则：{missing}"
