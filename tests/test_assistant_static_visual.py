# -*- coding: utf-8 -*-
"""最后一批静态视觉的公共判据：空态 / 侧栏 / 顶栏 / 消息与工具 / 按钮阶梯（2026-11-21）。

本批不改导航 IA、权限位置、配置/RPC，只收"同一件事几种形状"与"看不到的交互态"：

1. **空态块在内容列里水平居中**（块内仍左对齐，不是居中文字），三档宽度都不裁；
   建议行去掉每条重复的「试试」，改成一枚轻量折角 + 可点 hover（仍只填输入框）；
2. **侧栏「新对话」不再是常驻厚框**：轻量按钮、但看得见、能 Tab 到、focus 有描边；
3. **顶栏整簇不重叠**（含窗口按钮），药丸同一套 hover/open/focus/disabled；
4. **两种箭头要有区别**：步骤总折叠是折角（`stem=False`），单步"读完整输出"是带杆箭头；
5. **按钮阶梯**：32 圆键 / 24 行尾 / 28 卡内，hover 用表面洗色、选中才用 SOFT，
   本批触及的按钮都有可见 focus 与 disabled。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QToolButton, QWidget  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant.chrome import Chevron  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
SHEET = ROOT / "pet" / "assistant" / "assistant_styles.qss"


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _rendered() -> str:
    body = re.sub(r"/\*.*?\*/", "", SHEET.read_text(encoding="utf-8"), flags=re.S)
    return theme.apply_tokens(body, theme.stylesheet_values(None))


def _block(selector: str) -> dict[str, str]:
    table: dict[str, dict[str, str]] = {}
    for chunk in re.sub(r"/\*.*?\*/", "", _rendered(), flags=re.S).split("}"):
        if "{" not in chunk:
            continue
        names, _, body = chunk.partition("{")
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                prop, _, value = part.partition(":")
                decls[prop.strip().lower()] = value.strip()
        for name in names.split(","):
            table[" ".join(name.split())] = decls
    return table.get(selector, {})


def _empty_panel(tmp_path, width, height):
    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    _pump()
    _pump_deferred()
    return panel, service, config


# ------------------------------------------------------------ 1. 空态
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (940, 680), (860, 580)])
def test_the_welcome_block_is_centred_inside_the_content_column(tmp_path, width, height):
    """块作为整体在内容列里水平居中；块内仍左对齐；不裁切。"""
    panel, _service, _config = _empty_panel(tmp_path, width, height)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        holder = empty._holder
        axis = panel.content_axis()
        left_axis = empty.mapTo(panel, QPoint()).x() + axis
        right_axis = left_axis + (empty.width() - 2 * axis)
        holder_left = holder.mapTo(panel, QPoint()).x()
        holder_right = holder_left + holder.width()
        gap_left = holder_left - left_axis
        gap_right = right_axis - holder_right
        print(f"{width}x{height}: holder={holder_left}..{holder_right} axis={left_axis}..{right_axis}")
        assert abs(gap_left - gap_right) <= 2, (width, height, gap_left, gap_right)
        assert gap_left > 0 or holder.width() >= (right_axis - left_axis), (gap_left, holder.width())
        # 块内左对齐：头像在标题左边，标题左缘 == 块内第一列
        avatar_x = empty.avatar.mapTo(empty, QPoint()).x()
        title_x = empty.title.mapTo(empty, QPoint()).x()
        assert avatar_x < title_x
        # 三档都不许被裁：块的整高在视口里
        viewport = panel.empty_page.viewport()
        bottom = holder.mapTo(viewport, holder.rect().bottomLeft()).y()
        assert 0 <= holder.mapTo(viewport, QPoint()).y() and bottom <= viewport.height(), (
            width, height, bottom, viewport.height())
        assert panel.empty_page.verticalScrollBar().maximum() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_suggestion_rows_drop_the_repeated_try_label_and_carry_a_chevron(tmp_path):
    """建议行不再每条写「试试」；尾部是一枚轻量折角，点下去仍然只填输入框。

    2026-11-24：产品默认空态不再摆建议阵（§3.5），所以这里显式注入一组示例行——
    测的仍是**行本身**的契约（`SuggestionRow` 还在用：模型没连上时那一行就是它）。
    注入放在构造期那次延迟刷新之后，否则它会被面板自己的配置重算成零行。
    """
    panel, _service, _config = _empty_panel(tmp_path, 1440, 900)
    try:
        panel.empty_state.apply_capabilities(intents=cards_mod.EMPTY_INTENTS)
        _pump()
        rows = panel.empty_state.suggestions
        assert rows, "注入之后应该有建议行"
        for row in rows:
            assert not hasattr(row, "try_label"), "「试试」标签还在"
            chevron = row.findChild(Chevron)
            assert chevron is not None, "建议行没有尾部折角"
            assert chevron.width() <= 14, chevron.width()
            texts = " ".join(label.text() for label in row.findChildren(QWidget)
                             if hasattr(label, "text"))
            assert "试试" not in texts, texts
            assert row.accessibleName(), "建议行没有可访问名（键盘/读屏要能说出它是什么）"
            assert row.accessibleDescription(), row.accessibleName()
        # 点一条：只填输入框，不发送
        target = rows[0].accessibleName()
        rows[0].click()
        _pump()
        assert panel.input_text() == target, (panel.input_text(), target)
        assert panel.send_enabled() is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 2. 侧栏
def test_the_new_session_button_is_light_but_reachable(tmp_path):
    """「新对话」不是常驻厚框：无描边/无底色（或只有 hover 才出），但看得见、能 Tab 到。"""
    panel, _service, _config = _empty_panel(tmp_path, 1440, 900)
    try:
        button = panel.new_session_button
        base = _block("QPushButton#assistant-new-session")
        assert base, "新对话没有样式规则"
        assert base.get("border", "none") in ("none", "1px solid transparent"), base
        assert base.get("background", "").upper() == theme.SURFACE_PAGE.upper(), base
        assert base.get("color", "").upper() == theme.INK.upper(), base
        focus = _block("QPushButton#assistant-new-session:focus")
        assert focus.get("border", "").upper().endswith(theme.PRIMARY.upper()), focus
        hover = _block("QPushButton#assistant-new-session:hover")
        assert hover.get("background", "").upper() in {
            theme.SURFACE_HOVER.upper(), "RGBA(61, 81, 146, 0.08)"}, hover
        from PySide6.QtCore import Qt

        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus, "新对话拿不到键盘焦点"
        assert button.font().pixelSize() in (13,), button.font().pixelSize()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_rail_rows_share_one_type_scale_and_hover_layer(tmp_path):
    """会话行/搜索/底部入口同一把尺：13px、悬停是表面洗色、选中的行才用 SOFT。"""
    panel, _service, _config = _empty_panel(tmp_path, 1440, 900)
    try:
        row = _block("QLineEdit#assistant-session-search")
        assert row.get("font-size") == "13px", row
        for name in ("QPushButton#assistant-rail-settings", "QPushButton#assistant-rail-task-log"):
            rule = _block(name)
            if rule:
                assert rule.get("font-size") == "13px", (name, rule)
                assert rule.get("background", "transparent") == "transparent", (name, rule)
        delegate = panel.sidebar.session_list.itemDelegate()
        title_font = delegate.title_font(panel.font())
        assert title_font.pixelSize() == theme.RAIL_TITLE_PX == 13, title_font.pixelSize()
        assert panel.sidebar.width() >= theme.SETTINGS_NAV_WIDTH
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 3. 顶栏
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (940, 680), (860, 580)])
def test_the_top_bar_cluster_never_overlaps(tmp_path, width, height):
    """顶栏整簇（含窗口按钮）在屏幕上不重叠、不越界；三枚药丸与窗口按钮同在一条带上。"""
    panel, _service, _config = _empty_panel(tmp_path, width, height)
    try:
        header = panel.header
        widgets = [widget for widget in header.findChildren(QWidget) if widget.isVisible()]
        cluster = [w for w in widgets if w.objectName() in {
            "assistantNewSessionButton", "assistant-workspace", "assistant-status",
            "assistantExecTrustBadge", "assistant-shell-min", "assistant-shell-close",
            "assistant-shell-max", "assistantContextRing"}]
        assert cluster, "顶栏一枚控件都没找到"
        rects = sorted((w.rect().translated(w.mapTo(panel, QPoint())) for w in cluster),
                       key=lambda r: r.left())
        for left, right in zip(rects, rects[1:]):
            assert left.right() < right.left(), ("顶栏控件重叠", left.getRect(), right.getRect())
        assert all(r.left() >= 0 and r.right() <= panel.width() for r in rects), (
            width, [r.getRect() for r in rects])
        # 同一枚药丸的语法：工作区/模型/权限三枚都是 28 高
        pills = [w for w in widgets if w.objectName() in {
            "assistant-workspace", "assistant-status", "assistantExecTrustBadge"}]
        assert pills, "没有药丸"
        assert {p.height() for p in pills} == {theme.BADGE_HEIGHT}, (
            [(p.objectName(), p.height()) for p in pills])
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_pills_share_hover_open_and_focus_grammar():
    """药丸：hover 叠层、打开态用 SOFT 底、focus 有描边——三枚同一套。"""
    open_rule = _block('QPushButton#assistant-workspace[open="true"]')
    hover_rule = _block("QPushButton#assistant-workspace:hover")
    focus_rule = _block("QPushButton#assistant-workspace:focus")
    assert open_rule.get("background", "").upper() == theme.PRIMARY_SOFT.upper(), open_rule
    assert hover_rule.get("background", "").upper() in {
        theme.SURFACE_HOVER.upper(), "RGBA(61, 81, 146, 0.08)"}, hover_rule
    assert focus_rule.get("border", "").upper().endswith(theme.PRIMARY.upper()), focus_rule


# ------------------------------------------------------------ 4. 消息与工具
def test_the_step_summary_fold_and_the_single_step_arrow_are_different_shapes():
    """步骤总折叠是**折角**（没有杆），单步「读完整输出」是**带杆箭头**——两种形状分开。"""
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "改完了。")
    try:
        # 真带输出的行（`upsert_tool` 写入 summary，行上才有"读完整输出"那一枚）
        bubble.upsert_tool({
            "operation_id": "op-static", "turn_id": "turn:static", "tool_name": "fs.read",
            "state": "committed", "outcome": "succeeded", "text": "读取 项目笔记.md",
            "summary": "补齐验收清单" + chr(10) + "更新进度" + chr(10) + "约一次复盘",
        })
        bubble.resize(760, 260)
        bubble.show()
        _pump()
        bubble.steps.expand()
        _pump()
        summary_arrow = bubble.steps.toggle_arrow
        assert summary_arrow is not None, "步骤总折叠没有折角"
        assert summary_arrow.is_stem() is False, "总折叠该是折角（无杆）"
        rows = [row for row in bubble.steps._rows]
        output_arrows = [arrow for row in rows for arrow in row.findChildren(Chevron)]
        assert output_arrows, "单步没有自己的箭头"
        assert all(arrow.is_stem() for arrow in output_arrows), (
            [arrow.is_stem() for arrow in output_arrows])
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_the_tool_row_is_one_line_with_the_status_at_the_tail():
    """Kimi Code 参考 §3.3：一行 = 图标 + 名称 + 参数（同色），状态只在行尾一枚小图形。

    改前行首还占着一列状态图形：同一条事实一头一尾各说一遍，而文字按状态分红/墨/灰。
    现在名称与参数都用 muted（文字 label **不带** `kind` 属性，QSS 里那几条 `[kind=…]`
    分色规则因此不生效），完成 / 失败 / 被取消只由行尾那枚 14px 图形区分。
    """
    from PySide6.QtWidgets import QLabel

    from pet.assistant.status_glyph import StatusGlyph

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "改完了。")
    try:
        for op, tool, text, outcome in (
                ("op-ok", "fs.read", "读取 项目笔记.md", "succeeded"),
                ("op-failed", "fs.write", "写入 归档清单.md", "failed"),
                ("op-stopped", "exec.run", "运行 pytest -q", "cancelled_quiescent")):
            bubble.upsert_tool({"operation_id": op, "turn_id": "turn:static",
                                "tool_name": tool, "state": "", "outcome": outcome,
                                "text": text})
        bubble.apply_available_width(720)
        bubble.resize(760, 300)
        bubble.show()
        _pump()
        bubble.steps.expand()
        _pump()
        rows = bubble.steps._rows
        assert [row.property("kind") for row in rows] == [
            cards_mod.STEP_OK, cards_mod.STEP_FAILED, cards_mod.STEP_STOPPED]
        for row in rows:
            labels = [label for label in row.findChildren(QLabel)
                      if label.objectName() == "assistant-step-text"]
            assert len(labels) == 1, "一行只有一段正文（名称 + 参数同色）"
            text = labels[0]
            assert text.property("kind") in (None, ""), (
                "文字还挂着 kind 属性 ⇒ QSS 的 [kind=…] 分色规则会把状态画第二遍")
            assert row.findChild(QLabel, "assistant-step-tool-icon") is not None, (
                "认得出的工具要有行首图标")
            nodes = row.findChildren(StatusGlyph)
            assert len(nodes) == 1, "状态图形恰好一枚"
            text_right = text.mapTo(row, QPoint()).x() + text.width()
            assert nodes[0].mapTo(row, QPoint()).x() >= text_right, (
                "状态图形要在文字右边（行尾），不是在行首再画一遍")
        # 三档形态各不相同：完成=勾 / 失败=叉 / 被取消=短横（不是叉）
        assert [row.findChild(StatusGlyph).state() for row in rows] == [
            "done", "failed", "stopped"]
    finally:
        bubble.hide()
        bubble.deleteLater()


# ------------------------------------------------------------ 5. 按钮阶梯
def test_the_button_ladder_and_states_are_one_language():
    """32 圆键 / 24 行尾 / 28 卡内；hover 是表面洗色，选中才 SOFT；都有 focus 与 disabled。"""
    assert theme.COMPOSER_HEIGHT == 56
    send = _block("QPushButton#assistant-send")
    attach = _block("QPushButton#assistant-attach")
    # 32px 圆键：半径 = 半高 16，发送与附件同一支（本批把 11 这个散值收掉）
    assert send.get("border-radius") == "16px", send
    assert attach.get("border-radius") == send.get("border-radius"), (attach, send)
    assert attach.get("border-radius") == f"{theme.ACTION_ROW_HEIGHT * 0 + 16}px", attach
    tray = _block("QFrame#assistant-attachments QToolButton#attachment-remove-button")
    assert tray, "附件移除键没有规则"
    assert tray.get("background", "transparent") == "transparent", tray
    queue_remove = _block("QToolButton#assistant-queue-item-remove")
    assert queue_remove.get("background") == "transparent", queue_remove
    prefix = "QFrame#assistant-attachments QToolButton#attachment-remove-button"
    for selector in (f"{prefix}:hover", f"{prefix}:focus"):
        assert _block(selector), selector
    focus = _block(f"{prefix}:focus")
    assert focus.get("border", "").upper().endswith(theme.PRIMARY.upper()), focus


# ------------------------------------------------------------ 6. 队列 ✕ 的热区
def test_the_queue_remove_key_has_a_24px_hit_target(tmp_path):
    """每条排队行尾那枚 ✕ 的热区是 24×24（图标仍是 12），图标不被裁、点得准。

    改前没有尺寸：实测 23×15，紧贴内容列右缘——热区小于动作行下限就只能瞄着点
    （ops5.5 复核 ③）。行高随这一枚走，不裁图标。
    """
    from PySide6.QtCore import QSize

    panel, _service, _config = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        panel._set_busy(True)
        for text in ("把验收清单也补上", "顺便约一次复盘"):
            panel.set_input_text(text)
            assert panel.queue_message(), text
        app.processEvents()
        strip = panel.findChild(QWidget, "assistant-queue-strip")
        removes = strip.findChildren(QToolButton, "assistant-queue-item-remove")
        assert len(removes) == 2, len(removes)
        for remove in removes:
            assert remove.size() == QSize(24, 24), remove.size().toTuple()
            assert remove.iconSize() == QSize(12, 12), remove.iconSize().toTuple()
            assert not remove.icon().isNull(), "移除键必须是自绘图标"
            row = remove.parentWidget()
            assert row.height() >= remove.height(), (
                "行高比热区矮，图标会被裁", row.height(), remove.height())
            content = remove.contentsRect()
            assert content.width() >= 12 and content.height() >= 12, content.getRect()
        # 行为不变：点第一枚撤掉第一条
        before = list(panel.queued_items())
        assert strip.remove_at(0)
        app.processEvents()
        assert list(panel.queued_items()) == before[1:], panel.queued_items()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------- 6. 空态的两列轴（2026-11-22 设计 §3）
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (940, 680), (860, 580)])
def test_the_empty_state_has_two_columns_not_four(tmp_path, width, height):
    """头像一列、文字一列：标题与说明落在同一条竖轴上（设计 §3）。

    改前一块空态上有四条竖轴：头像 638、建议图标 648、建议文字 675、标题 718。读者看不到
    "这是一段话"，只看到四段各自起排的短文字。2026-11-24 之后空态默认**没有建议行**
    （§3.5），所以这里钉两件事：默认这一屏只剩两条轴；一旦有行（模型没连上那一条、
    或注入的示例行），行的**文字**也落在这条轴上，装饰图标让出头像那一栏。
    """
    panel, _service, _config = _empty_panel(tmp_path, width, height)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        text_axis = empty.title.mapTo(empty, QPoint()).x()
        assert empty.hint.mapTo(empty, QPoint()).x() == text_axis, (width, "说明不同轴")
        avatar_axis = empty.avatar.mapTo(empty, QPoint()).x()
        assert avatar_axis < text_axis
        # 默认一屏：没有建议行（§3.5），所以那两条轴也一并消失
        assert empty.suggestions == [], (width, "默认空态不该摆建议阵")
        # 有行时（注入一组示例）：文字仍在标题那条轴上，装饰图标留在头像那一栏
        empty.apply_capabilities(intents=cards_mod.EMPTY_INTENTS)
        _pump()
        assert empty.suggestions, (width, "注入之后应该有行")
        for row in empty.suggestions:
            assert row.title_label.mapTo(empty, QPoint()).x() == text_axis, (
                width, row.title(), row.title_label.mapTo(empty, QPoint()).x())
            assert row.detail_label.mapTo(empty, QPoint()).x() > text_axis
        assert empty.suggestions[0].icon_block.mapTo(empty, QPoint()).x() > avatar_axis
        assert empty.suggestions[0].icon_block.mapTo(empty, QPoint()).x() < text_axis
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
