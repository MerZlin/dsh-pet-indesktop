from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtTest import QTest

from pet.assistant import cards as cards_mod
from pet.assistant import theme
from pet.assistant.task_tree import ChildRow
from pet.assistant.task_tree_view import SubtaskPanel
from tests import test_assistant_background_view as background
from tests.test_assistant_panel import _pump_deferred

background_card = background.background_card


def test_background_does_not_repeat_age_or_state(background_card):
    card, row = background_card()
    text = background._visible_background_text(card)
    ages = re.findall(r"(?:已运行|已跑|已)\s*65\s*秒", text)
    print(f"background: ages={len(ages)}, running={text.count('进行中')}")
    assert not ages, text
    # 2026-11-21：行右侧**允许**把运行状态说成一句话（图形 + 一个词），但只许出现一次，
    # 而且不许多出一句"已运行 65 秒"那种把秒数重复一遍的句子。
    assert text.count("进行中") == 1, text
    assert row.lifetime_label.text() == "65 秒"
    assert "状态" not in text, text
    assert row.log.font().pixelSize() == theme.AUX_PX
    metrics = QFontMetrics(row.log.font())
    assert metrics.horizontalAdvance("iiii") == metrics.horizontalAdvance("WWWW") > 0
    assert row.log.palette().text().color() != row.detail_label.palette().windowText().color()


def test_background_stop_stays_on_row_and_retain_moves_to_output(background_card):
    _, row = background_card()
    assert row.stop_button.geometry().right() == row.contentsRect().right()
    assert row._detail.isAncestorOf(row.retain_button)
    assert row.retain_button.isVisible()
    row.expand_button.click()
    assert row.stop_button.isVisible() and not row.retain_button.isVisible()


@pytest.mark.parametrize(("budgets", "expected"), [((600_000, 300_000), "10 分"), ((61_000,), "1 分 1 秒"), ((0,), "")])
def test_subtask_summary_displays_the_budget_not_elapsed_time(budgets, expected):
    background._qapp()
    view = SubtaskPanel()
    try:
        view.show_rows(tuple(ChildRow(task_id=f"task:{i}", wall_clock_ms=ms) for i, ms in enumerate(budgets)))
        assert "用时" not in view.title_text()
        if expected:
            assert f"最长 {expected}" in view.header.toolTip()
        else:
            assert "时限" not in view.title_text()
    finally:
        view.deleteLater()


@pytest.mark.parametrize(("service", "state", "token", "color"), [
    ({"state": "exited", "exitCode": 0}, "done", "SUCCESS", theme.SUCCESS),
    ({"state": "exited", "exitCode": 1}, "failed", "INLINE_FAILURE", "#A33D43"),
    ({"state": "unknown"}, "stopped", "INK_3", theme.INK_3),
])
def test_status_tokens_reach_the_visible_palette(background_card, service, state, token, color):
    """状态图形画成哪个形态、用哪个令牌色——**图形**判据，不再看字符。"""
    _, row = background_card(**service)
    if token:
        assert theme.TOKENS.get(token) == color
    assert row.glyph_state() == state, (row.glyph_state(), state)
    assert row.status_glyph.isVisible()
    assert QColor(row.status_glyph.color()) == QColor(color)


@pytest.fixture
def approval_clipboard():
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance()
    assert application.platformName() == "offscreen"
    clipboard = application.clipboard()
    clipboard.setText("synthetic clipboard sentinel")
    yield clipboard
    clipboard.clear()


def test_format_question_various_operations():
    """测试 _format_question 对不同操作生成自然问句，不能把所有 .md 都说成写入。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import APPROVAL_ALLOW_TEXT, ApprovalCard

    card = ApprovalCard()

    # 写 .md：保留写入
    assert card._format_question("写入 项目笔记.md") == "允许肥鱼写入「项目笔记.md」吗？"
    card.show_request(SimpleNamespace(
        request_id="req:write-md",
        summary="fs.write: fs.write on C:/work/README.md",
        raw={"toolName": "fs.write", "normalizedTarget": "C:/work/README.md"},
        options=("allow", "deny"),
    ))
    assert "写入" in card.question_label.text() and "README.md" in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 读 .md：必须是读取，绝不能写成「写入」
    # 回归（本轮修复）：上一条卡面还停着 `fs.write` 的 raw，裸摘要**不得继承**它——
    # 没给 raw 时动作只能由这一句摘要自己说，否则「读取 项目笔记.md」被说成写入。
    assert card._request_raw.get("toolName") == "fs.write"  # 前提：上一条 raw 还在
    assert card._format_question("读取 项目笔记.md") == "允许肥鱼读取「项目笔记.md」吗？"
    assert "读取" in card._format_question("读取 项目笔记.md")
    assert "写入" not in card._format_question("读取 项目笔记.md")
    # 反方向同样不许过度收紧：同一状态下写摘要仍然说写入
    assert "写入" in card._format_question("写入 未命名.md")
    card.show_request(SimpleNamespace(
        request_id="req:read-md",
        summary="fs.read: fs.read on C:/work/README.md",
        raw={"toolName": "fs.read", "normalizedTarget": "C:/work/README.md"},
        options=("allow", "deny"),
    ))
    assert "读取" in card.question_label.text() and "写入" not in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 执行含 .md 参数的命令：必须是执行，绝不能写成「写入」
    assert "执行" in card._format_question("exec.run: exec.run on pandoc README.md")
    assert "写入" not in card._format_question("exec.run: exec.run on pandoc README.md")
    card.show_request(SimpleNamespace(
        request_id="req:exec-md",
        summary="exec.run: exec.run on pandoc README.md",
        raw={"toolName": "exec.run", "normalizedTarget": "pandoc README.md"},
        options=("allow", "deny"),
    ))
    assert "执行" in card.question_label.text() and "写入" not in card.question_label.text()
    assert card.allow_button.text() == APPROVAL_ALLOW_TEXT

    # 非 .md 操作：直接整合摘要，保留实际动作
    assert card._format_question('写入 "main.py"') == '允许肥鱼写入 "main.py"吗？'
    assert card._format_question("执行 npm install") == "允许肥鱼执行 npm install吗？"
    assert card._format_question("读取文件列表") == "允许肥鱼读取文件列表吗？"
    assert card._format_question("创建新文件夹") == "允许肥鱼创建新文件夹吗？"
    assert card._format_question("修改配置") == "允许肥鱼修改配置吗？"
    card.deleteLater()
