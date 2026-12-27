# -*- coding: utf-8 -*-
"""全助手视觉基础清账的机器守卫（2026-11-21 第三批）。

这一批不新增动效、不动设置 IA/配置/Harness 行为，只把"同一样东西两套画法/两套色号"收干净：

1. **占位符必须全解析**：`assistant_styles.qss` 经 `theme.apply_tokens` 之后不许残留任何
   `__NAME__`——残留的占位符 Qt 当作非法值，整条声明会被丢掉（屏上就是"设了却没生效"）。
2. **样式表零字面色**：所有颜色走 `theme.TOKENS`；第二支蓝 `#3B5BDB` 必须消失
   （主色只取品牌 `WATER #3D5192`）。
3. **静态状态只有一套画法**：步骤结果、失败/停止、队列移除这些**静态**显示用自绘
   （`StatusGlyph` / 自绘叉），不再用 `✓✕●○■` 字体字符；StepBar 的脉冲节点是真实
   动态组件，本批不碰。
4. **危险色的语义**：撤销、普通停止/取消静息是 `INK_3`，只有 hover/focus 或真正失败才
   用 `DANGER`；后台运行时长永远不是红的；顶栏更宽的权限档用 `WARN`，不是故障红。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QLabel, QToolButton  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import mode_chip as mode_chip_mod  # noqa: E402
from pet.assistant import queue_strip as queue_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.activity_dock import ActivityDock  # noqa: E402
from pet.assistant.status_glyph import StatusGlyph  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
SHEET_PATH = ROOT / "pet" / "assistant" / "assistant_styles.qss"

#: 字体字符画出来的状态记号：静态状态里一个都不许留（脉冲节点是自绘的，不在此列）。
TYPED_STATUS = frozenset("✓✕✖●○◐■▸▾")


def _rendered_sheet() -> str:
    from tests.test_assistant_visual_tokens import _rendered_sheet as render

    return render()


def _blocks() -> dict[str, dict[str, str]]:
    from tests.test_assistant_visual_tokens import _blocks as blocks

    table: dict[str, dict[str, str]] = {}
    for selector, decls in blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    return table


def _pump() -> None:
    for _ in range(3):
        app.processEvents()


# ------------------------------------------------------------ 1. 占位符
def test_no_unresolved_placeholder_survives_token_substitution():
    """渲染后的样式表里不许残留 `__NAME__`（残留 = Qt 丢掉整条声明）。"""
    rendered = _rendered_sheet()
    leftovers = sorted(set(re.findall(r"__[A-Za-z_0-9]+__", rendered)))
    assert not leftovers, f"未被 theme.TOKENS 解析的占位符：{leftovers}"
    # 三个已经踩过的坑单独点名（回归定位更快）
    for name in ("__PRIMARY_HOVER__", "__INK_NORMAL__", "__MUTED__"):
        assert name not in rendered, name


def test_every_placeholder_in_the_template_has_a_token():
    """模板里的每一个 `__NAME__` 都必须能在 `theme.TOKENS` 里查到（写死的守卫）。"""
    template = re.sub(r"/\*.*?\*/", "", SHEET_PATH.read_text(encoding="utf-8"), flags=re.S)
    used = set(re.findall(r"__([A-Z_0-9]+)__", template))
    missing = sorted(name for name in used if name not in theme.TOKENS)
    assert not missing, f"模板用了 TOKENS 里没有的键：{missing}"


# ------------------------------------------------------------ 2. 字面色 / 第二支蓝
def test_the_rendered_stylesheet_carries_no_literal_colour():
    """所有颜色都从令牌来：渲染后的样式表零字面色。"""
    from tests.test_assistant_visual_tokens import KIMI_COLOURS, PALETTE

    rendered = _rendered_sheet()
    allowed = {value.upper() for value in PALETTE.values()} | KIMI_COLOURS
    stray = sorted({found.upper() for found in re.findall(r"#[0-9a-fA-F]{6}\b", rendered)}
                   - allowed)
    assert not stray, f"样式表里还有字面色：{stray}"
    # 更硬的一条：模板本身就该零字面量（不靠"恰好等于某个令牌值"蒙过去）
    template = re.sub(r"/\*.*?\*/", "", SHEET_PATH.read_text(encoding="utf-8"), flags=re.S)
    literals = sorted(set(re.findall(r"#[0-9a-fA-F]{6}\b", template)))
    assert not literals, f"QSS 模板里还有字面色：{literals}"


def test_the_second_blue_is_gone():
    """第二支蓝 `#3B5BDB` 在助手的两份样式表与全部模块里都不许再出现。"""
    paths = [SHEET_PATH,
             ROOT / "pet" / "assistant" / "settings_visual.qss",
             *sorted((ROOT / "pet" / "assistant").glob("*.py"))]
    offenders = [path.name for path in paths if "#3B5BDB" in path.read_text(encoding="utf-8").upper()]
    assert not offenders, offenders


def test_the_settings_sheet_uses_the_same_primary_and_ink_tokens():
    """设置页那份局部样式表也不许绕开令牌：主色与字色都是 `__TOKEN__`。"""
    text = (ROOT / "pet" / "assistant" / "settings_visual.qss").read_text(encoding="utf-8")
    body = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    for literal in ("#3B5BDB", "#1A1D21", "#3C4149", "#8A9099", "#5B6169", "#D8DCE2"):
        assert literal not in body.upper(), literal
    # 它确实用了令牌（不是把字面量删了却没接上）
    assert "__PRIMARY__" in body and "__INK__" in body


def test_the_three_former_placeholders_map_to_semantic_tokens():
    """三个占位符的落点就是语义最近的那支既有令牌（不新造含糊色名）。"""
    blocks = _blocks()
    allow_hover = blocks['QPushButton#assistant-inline-action[decision="allow"]:hover']
    assert allow_hover["background"].upper() == theme.PRIMARY_DEEP.upper(), allow_hover
    assert blocks["QLabel#assistant-approval-question"]["color"].upper() == theme.INK.upper()
    # 审批的「拒绝」不再是审批专属样式：它走决策卡的 danger 一档，hover 底色是
    # `theme.FAIL_BG`（ops5.5 复核 ⑧ 之后 `#assistant-approval-deny` 没有专属规则了）。
    deny_hover = blocks['QPushButton[decisionAction="true"][danger="true"]:hover']
    assert deny_hover["background"].upper() == theme.FAIL_BG.upper(), deny_hover
    # 中性叠层仍然只有 `HOVER` 这一支（同一条断言换个落点，判据没放宽）
    neutral_hover = blocks['QPushButton[decisionAction="true"]:hover']
    assert neutral_hover["background"].upper() == "" + theme.TOKENS["HOVER"].upper() + "", neutral_hover
    assert "QPushButton#assistant-approval-deny" not in blocks, (
        "审批按钮又长回了专属样式规则（那就是第二个例外）")


# ------------------------------------------------------------ 3. 静态状态只有一套画法
def test_the_step_row_status_is_painted_not_typed():
    """步骤行状态 = 自绘图形；行里不许再有 `✓/●/✕/○` 这类文字状态。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "改完了。")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("✍️ 写完 归档清单.md")
        bubble.resize(700, 240)
        bubble.show()
        _pump()
        rows = bubble.steps._rows
        assert rows, "没有步骤行"
        for row in rows:
            glyph = row.findChild(StatusGlyph)
            assert glyph is not None, row.objectName()
            assert glyph.state() in {"done", "running", "failed", "stopped", "pending"}
            typed = [label.text() for label in row.findChildren(QLabel)
                     if label.isVisible() and set(label.text()) & TYPED_STATUS
                     and len(label.text()) <= 2]
            assert not typed, ("行里还有文字状态记号", typed)
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_the_runtime_row_status_is_painted_and_uses_token_colours():
    """运行态行：失败 / 停下 / 在跑都是自绘图形，颜色只从令牌来。"""
    def bubble_for(step) -> asst_cards.AssistantBubble:
        bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
        bubble.resize(700, 240)
        bubble.show()
        step(bubble)
        _pump()
        return bubble

    def glyph_of(bubble):
        glyph = bubble.runtime_row.findChild(StatusGlyph)
        assert glyph is not None, "运行态行没有自绘状态图形"
        return glyph

    failed = bubble_for(lambda b: (b.set_state("failed"), b.fail("读取失败")))
    try:
        glyph = glyph_of(failed)
        assert glyph.state() == "failed"
        assert glyph.color().upper() == theme.INLINE_FAILURE.upper()
        assert "✕" not in failed.runtime_text.text(), "图形已经说了，正文不再拼一遍叉号"
    finally:
        failed.hide()
        failed.deleteLater()

    stopped = bubble_for(lambda b: (b.set_state("streaming"), b.stopped()))
    try:
        glyph = glyph_of(stopped)
        assert glyph.state() == "stopped"
        assert glyph.color().upper() == theme.INK_3.upper(), (
            "普通停下不许染红：它是「没做完」，不是「出错了」")
    finally:
        stopped.hide()
        stopped.deleteLater()

    running = bubble_for(lambda b: b.set_state("streaming"))
    try:
        assert glyph_of(running).state() == "running"
        assert glyph_of(running).color().upper() == theme.INLINE_ACTIVE.upper()
    finally:
        running.hide()
        running.deleteLater()


def test_the_queue_remove_affordance_is_drawn_not_typed():
    """队列移除是自绘叉（图标），不是 `✕` 字符。"""
    strip = queue_mod.QueueStrip()
    try:
        strip.render({"chips": ({"message_id": "m1", "first_line": "第一句"},),
                      "summary": "排队 1 条 · 这一轮结束后自动发出",
                      "can_send_now": True})
        strip.show()
        _pump()
        remove = strip.findChild(QToolButton, "assistant-queue-item-remove")
        assert remove is not None
        assert not (set(remove.text()) & TYPED_STATUS), remove.text()
        assert not remove.icon().isNull(), "自绘叉必须落成图标"
    finally:
        strip.hide()
        strip.deleteLater()


# ------------------------------------------------------------ 4. 危险色语义
def test_stop_and_undo_are_not_red_at_rest():
    """停止 / 撤销的**静息**色是次级灰；只有悬停、聚焦或真失败才用危险色。"""
    blocks = _blocks()
    stop = blocks['QPushButton#assistant-inline-action[destructive="true"]']
    assert stop["color"].upper() == theme.INK_3.upper(), stop
    rewind = blocks["QPushButton#assistant-rewind"]
    assert rewind["color"].upper() == theme.INK_MUTED.upper(), rewind
    for selector in ('QPushButton#assistant-inline-action[destructive="true"]:hover',
                     'QPushButton#assistant-inline-action[destructive="true"]:focus',
                     "QPushButton#assistant-rewind:hover",
                     "QPushButton#assistant-rewind:focus"):
        assert blocks[selector]["color"].upper() == theme.FAIL_TEXT.upper(), (selector, blocks[selector])
    failed = blocks['QLabel#assistant-step-text[kind="failed"]']
    assert failed["color"].upper() == theme.INK_2.upper(), "失败证据正文保持次级墨色（结论另说）"


def test_a_running_service_duration_is_never_red(tmp_path):
    """后台服务的运行时长是元信息：任何状态下都不许是危险色。"""
    from tests.test_assistant_background_view import _FakeClient, _lane, _service_wire

    client = _FakeClient(services=[_service_wire()])
    previous = app.styleSheet()
    app.setStyleSheet(theme.stylesheet({}))       # 判色必须看**上屏**那一份
    try:
        lane, _panel = _lane(client)
        lane.refresh_background_services()
        for _ in range(6):
            app.processEvents()
        assert lane._background_panel is not None
        row = lane._background_panel.row_widgets()[0]
        colour = row.lifetime_label.palette().color(
            row.lifetime_label.foregroundRole()).name().upper()
        assert colour not in {theme.DANGER.upper(), theme.FAIL_TEXT.upper()}, colour
        assert colour in {theme.INK_3.upper(), theme.INK_4.upper()}, colour
        # 状态词与它的图形也不许是红的（在跑 = 主色）
        assert row.state_label.palette().color(
            row.state_label.foregroundRole()).name().upper() in {
                theme.INK_3.upper(), theme.INK_4.upper()}, row.state_text()
        assert row.glyph_state() == "running"
    finally:
        app.setStyleSheet(previous)


def test_a_wider_permission_tier_is_warn_not_failure():
    """顶栏更宽的权限档（免确认 / 自定义）用琥珀，不用故障红。"""
    blocks = _blocks()
    wide = blocks['QPushButton#assistantExecTrustBadge[wide="true"]']
    assert wide["color"].upper() == theme.WARN_TEXT.upper(), wide
    assert wide["background"].upper() == theme.WARN_BG.upper(), wide
    assert wide["border"].upper().endswith(theme.WARN_EDGE.upper()), wide


# ------------------------------------------------------------ 5. 焦点 / hover
def test_the_touched_controls_have_a_visible_focus_and_a_hover_layer():
    """本批触及的控件：focus 是可见描边（不是唯一一条下划线），hover 有叠层。"""
    blocks = _blocks()
    focus = blocks["QPushButton#assistant-inline-disclosure:focus"]
    assert focus.get("border", "").startswith("1px solid"), focus
    assert focus["border"].upper().endswith(theme.PRIMARY.upper()), focus
    head_hover = blocks["QPushButton#assistant-activity-head:hover"]
    assert head_hover["background"].upper() == "" + theme.TOKENS["HOVER"].upper() + "", head_hover
    head_focus = blocks["QPushButton#assistant-activity-head:focus"]
    assert head_focus["border"].upper().endswith(theme.PRIMARY.upper()), head_focus
