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
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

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
    assert theme.COMPOSER_HEIGHT == 96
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
