# -*- coding: utf-8 -*-
"""受控执行 v2：对话时间线里的执行卡片（阶段三b，SPEC §2.7.3 / §4.3-7）。

三条硬约束各一组断言：

1. **默认视图只有摘要行、正文不渲染**——判据是「控件树里都找不到正文」，不是「看不见」：
   一个隐藏的 `QPlainTextEdit` 文档照样能被 `findChildren` 读到。
2. 展开后**已知形态**被 `[redacted:<n>]` 替换，且正文截到 4 KiB。
3. 更新**每 100ms 最多一次**、队列**最多留最后一条**（有界、覆盖式）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit

from pet.chat.agent_exec_tool import CardSnapshot
from pet.chat import exec_card as card_module

SECRET = "sk-ABCDEFGH12345678"


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _snapshot(**overrides) -> CardSnapshot:
    values = dict(
        request_id="req-1",
        recipe_id="py_pytest",
        status="completed",
        code="ok",
        exit_code=0,
        out_bytes=2048,
        err_bytes=64,
        truncated=False,
        duration_ms=1234,
        body=f"token={SECRET}\nprinted 3 tests\n",
    )
    values.update(overrides)
    return CardSnapshot(**values)


# ---------------------------------------------------------------- 摘要行


def test_summary_line_carries_the_spec_fields():
    text = card_module.summary_line(_snapshot())
    assert "py_pytest" in text
    assert "已完成" in text and "ok" in text
    assert "退出码 0" in text
    assert "stdout 2.0 KB" in text and "stderr 64 B" in text
    assert "用时 1.2s" in text
    assert SECRET not in text


def test_summary_line_marks_truncation_and_failure_states():
    text = card_module.summary_line(
        _snapshot(status="output_limit", code="output_limit", truncated=True, exit_code=None)
    )
    assert "输出到限" in text
    assert "已达输出上限" in text
    assert "退出码" not in text


# ---------------------------------------------------------------- 折叠/展开


def test_default_view_has_no_body_anywhere_in_the_widget_tree(qt_app):
    """§4.3-7：默认视图找不到凭据串——连隐藏控件的文档里都不许有。"""
    card = card_module.ExecTaskCard()
    try:
        card.apply(_snapshot())
        texts = [card.summary.text()]
        for label in card.widget.findChildren(QLabel):
            texts.append(label.text())
        for view in card.widget.findChildren(QPlainTextEdit):
            texts.append(view.toPlainText())
        joined = "\n".join(texts)
        assert SECRET not in joined
        assert card.body.isHidden() is True
        assert card.body.toPlainText() == ""
        assert "py_pytest" in card.summary.text()
    finally:
        card.widget.deleteLater()
        qt_app.processEvents()


def test_expanding_redacts_known_forms(qt_app):
    card = card_module.ExecTaskCard()
    try:
        card.apply(_snapshot(body=f"token={SECRET}\nghp_{'A' * 24}\nok\n"))
        card.toggle.setChecked(True)
        qt_app.processEvents()
        text = card.body.toPlainText()
        assert card.body.isHidden() is False
        assert SECRET not in text
        assert "ghp_" not in text
        assert "[redacted:19]" in text  # `sk-` 那串共 19 个字符
        # 收起之后正文必须从控件里消失（不是只藏起来）
        card.toggle.setChecked(False)
        qt_app.processEvents()
        assert card.body.toPlainText() == ""
    finally:
        card.widget.deleteLater()
        qt_app.processEvents()


def test_expanded_body_is_capped_at_4k(qt_app):
    card = card_module.ExecTaskCard()
    try:
        card.apply(_snapshot(body="word " * 2000))
        card.toggle.setChecked(True)
        qt_app.processEvents()
        text = card.body.toPlainText()
        assert len(text) <= card_module.CARD_BODY_LIMIT + 60  # 4 KiB + 截断提示
        assert "只显示前" in text
    finally:
        card.widget.deleteLater()
        qt_app.processEvents()


def test_body_escapes_control_characters():
    text = card_module.body_text(_snapshot(body="a\x1bb\x00c"))
    assert "\\x1b" in text and "\\x00" in text
    assert "\x1b" not in text


def test_body_reports_empty_output():
    assert card_module.body_text(_snapshot(body="")) == "（没有输出）"


# ---------------------------------------------------------------- 节流与有界队列


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_the_model_renders_at_most_once_per_interval():
    clock = _Clock()
    model = card_module.ExecCardModel(interval_s=0.1, clock=clock)
    first = model.push(_snapshot(status="pending_confirm", request_id=""))
    assert first is not None  # 第一条立刻渲染
    clock.now = 0.05
    assert model.push(_snapshot(status="running", request_id="req-1")) is None  # 节流
    clock.now = 0.06
    assert model.push(_snapshot(status="completed", request_id="req-1")) is None
    clock.now = 0.2
    drained = model.drain()
    assert drained is not None
    assert drained.status == "completed"  # 只有最后一条留下（有界队列 = 1）


def test_the_deck_rebinds_the_pending_card_to_the_request():
    clock = _Clock()
    deck = card_module.ExecCardDeck(interval_s=0.1, clock=clock)
    first = deck.apply(_snapshot(request_id="", status="pending_confirm"))
    assert first is not None and first[0].startswith("pending:")
    clock.now = 0.5  # 越过 100ms 节流窗
    second = deck.apply(_snapshot(request_id="req-1", status="completed"))
    assert second is not None and second[0] == "req:req-1"
    assert "pending:" not in deck.keys()  # 整段执行只用一张卡片
    assert deck.model_for("req:req-1").latest.status == "completed"
    assert deck.model_for("req:req-1").rendered == 2  # 同一张卡片被复用，不是新建
