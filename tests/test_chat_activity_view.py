# -*- coding: utf-8 -*-
"""activity 展示（思考/联网过程面板 + 工具执行卡片落点）的直连回归。

4.5.0 C 线把这两块从 `pet/chat/widgets.py` 搬进 `pet/chat/activity_view.py`，
骨架只留接线。本文件钉住搬迁时**必须一模一样**的三件事：

1. 思考面板的可见性/摘要文案切换（默认隐藏 → 收到行才出现 → 收起为一行摘要）；
2. 执行卡片的**归属过滤**（别的会话的快照不串窗）；
3. 没有在途气泡时不留落点、有气泡时挂进去，且同一请求复用同一张卡片。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from pet.chat.activity_view import ExecCardPresenter, ThinkingPanel
from pet.chat.agent_exec_tool import CardSnapshot
from pet.chat.widgets import MessageBubble


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _panel() -> tuple[QWidget, ThinkingPanel]:
    """造一个最小宿主：面板把两个控件挂进宿主布局，自身不是控件（控件树与拆前相同）。"""
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    return host, ThinkingPanel(host, layout)


def _pump() -> None:
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def _snapshot(**overrides) -> CardSnapshot:
    values = dict(
        request_id="req-1",
        recipe_id="py_pytest",
        status="completed",
        code="ok",
        exit_code=0,
        out_bytes=32,
        err_bytes=0,
        truncated=False,
        duration_ms=100,
        body="3 passed\n",
        session_id="s1",
        turn_uid="u1",
    )
    values.update(overrides)
    return CardSnapshot(**values)


def _exec_card_count(bubble: MessageBubble) -> int:
    return sum(1 for w in bubble.findChildren(QWidget) if w.objectName() == "execTaskCard")


# ---------------------------------------------------------------- 思考面板


def test_thinking_panel_stays_hidden_until_it_gets_a_line(qt_app):
    host, panel = _panel()
    host.show()
    _pump()
    assert panel.toggle.isHidden()
    assert not panel.has_content
    assert panel.record == ("", [])


def test_thinking_panel_shows_summarises_and_collapses(qt_app):
    host, panel = _panel()
    host.show()
    panel.add_activity("🔍 正在搜索：天气")
    panel.append_reasoning("先看看搜索结果")
    panel.refresh()
    _pump()
    assert not panel.toggle.isHidden()
    assert panel.body.isVisible()
    assert "先看看搜索结果" in panel.body.text()
    assert "思考中" in panel.toggle.text()

    panel.finish()
    _pump()
    assert not panel.body.isVisible()  # 正文开始输出后收起成一行摘要
    assert "已联网搜索" in panel.toggle.text()
    assert "思考过程" in panel.toggle.text()
    assert panel.record == ("先看看搜索结果", ["🔍 正在搜索：天气"])


def test_thinking_panel_restore_starts_collapsed(qt_app):
    host, panel = _panel()
    panel.restore("先看结果", ["🔍 正在搜索：天气"])
    host.show()
    _pump()
    assert not panel.toggle.isHidden()
    assert not panel.toggle.isChecked()  # 回显时收起
    assert "先看结果" in panel.body.text()

    _empty_host, empty = _panel()
    empty.restore("", [])
    assert empty.toggle.isHidden()  # 无记录时视觉逐字节等于旧行为


# ---------------------------------------------------------------- 执行卡片


def test_presenter_ignores_another_sessions_snapshot(qt_app):
    bubble = MessageBubble("assistant", "")
    rendered = []
    presenter = ExecCardPresenter(
        session_id_provider=lambda: "s1",
        bubble_provider=lambda: bubble,
        on_rendered=lambda: rendered.append(1),
    )
    presenter.snapshot(_snapshot(session_id="s2"))
    assert presenter._cards == {}  # 别的窗口的会话：卡片不串窗
    assert _exec_card_count(bubble) == 0
    assert rendered == []


def test_presenter_without_an_in_flight_bubble_leaves_no_card(qt_app):
    presenter = ExecCardPresenter(
        session_id_provider=lambda: "s1",
        bubble_provider=lambda: None,
    )
    presenter.snapshot(_snapshot())
    assert presenter._cards == {}  # 这一格没有落点（结果仍会进工具结果）
    assert presenter._deck is not None  # 但快照已被登记


def test_presenter_mounts_one_card_per_request_on_the_bubble(qt_app):
    bubble = MessageBubble("assistant", "")
    rendered = []
    presenter = ExecCardPresenter(
        session_id_provider=lambda: "s1",
        bubble_provider=lambda: bubble,
        on_rendered=lambda: rendered.append(1),
    )
    presenter.snapshot(_snapshot(status="running"))
    presenter.snapshot(_snapshot(status="completed"))
    presenter.drain()

    assert list(presenter._cards) == ["req:req-1"]  # 同一请求只挂一张卡片
    assert _exec_card_count(bubble) == 1
    assert rendered  # 每次落点都刷新一次高度口径
    assert presenter._deck.model_for("req:req-1").latest.status == "completed"


def test_presenter_mounts_a_pending_card_before_the_request_exists(qt_app):
    bubble = MessageBubble("assistant", "")
    presenter = ExecCardPresenter(
        session_id_provider=lambda: "s1",
        bubble_provider=lambda: bubble,
    )
    presenter.snapshot(_snapshot(status="pending_confirm", request_id=""))
    keys = list(presenter._cards)
    assert len(keys) == 1 and keys[0].startswith("pending:")  # 已提交但还没有 request_id
    assert _exec_card_count(bubble) == 1
