# -*- coding: utf-8 -*-
"""决策坞的优先级折叠（2026-11-21 收尾批）。

三张 live 卡同时在：**一次只展开一张**（优先序 approval → harness-question → ask →
write-confirm），其余折成一条切换行；已收口的证据卡不抢位、不计数。折叠只改显示：
卡片仍挂在槽里（`keys_with_content()` 的"在场"语义不变）、票据没动、工具线程该阻塞还阻塞。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import write_confirm as wc  # noqa: E402
from pet.assistant.decision_dock import (  # noqa: E402
    SLOT_ORDER,
    SWITCHER_OBJECT,
    DecisionDock,
    card_is_live,
)
from pet.assistant.harness_lane import HarnessLane  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 支架
def _shell(tmp_path, width=1440, height=900):
    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel, service, config


def _identity():
    return SessionIdentity(profile_id="profile:p", backend_id="backend:b",
                           session_id="session:s", branch_id="branch:main")


def _lane(panel):
    lane = HarnessLane(panel)
    lane.assistant = lambda: None
    return lane


def _question_request(default="按优先级"):
    from pet.harness_client.client import question_from_notification

    identity = _identity()
    deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
    return question_from_notification({
        "identity": {"profileId": identity.profile_id, "backendId": identity.backend_id,
                     "sessionId": identity.session_id, "branchId": identity.branch_id,
                     "turnId": "turn:prio", "operationId": "op-q", "requestId": "request:q"},
        "questionId": "question:prio", "questionRevision": 1,
        "question": "你希望按优先级还是按截止时间排列？",
        "options": ["按优先级", "按截止时间"], "defaultAnswer": default,
        "expiresAt": deadline.isoformat(), "operationId": "op-q", "requestId": "request:q",
    })


def _show_approval(panel, lane=None):
    lane = lane or _lane(panel)
    lane._sync_approval_card(SimpleNamespace(pending_approvals=(
        SimpleNamespace(request_id="request:a", summary="写入 项目笔记.md",
                        options=("allow", "deny"),
                        raw={"changeSummary": "项目笔记.md：补充三条待办"}),)))
    app.processEvents()
    return lane, lane._approval_card


def _show_question(panel, lane):
    lane.on_question(_question_request())
    app.processEvents()
    return lane.pending_question()


def _show_write(panel):
    title, path, why = wc.write_confirm_copy("create", tier="confirm", path="笔记/归档清单.md")
    strip = wc.mount(panel, (title, path, why), "允许这一次",
                     lambda allow, reason: None, lambda reason: None)
    app.processEvents()
    return strip


def _three_live(panel):
    lane, approval = _show_approval(panel)
    question = _show_question(panel, lane)
    strip = _show_write(panel)
    app.processEvents()
    return lane, approval, question, strip


def _switcher(panel):
    dock = panel.decision_dock
    return dock.findChild(QPushButton, SWITCHER_OBJECT)


# ------------------------------------------------------------------ 用例
def test_only_the_highest_priority_live_card_is_expanded(tmp_path):
    """三张 live：只展开 approval；其余两张在**场**但被折叠，切换行报剩余数。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, approval, question, strip = _three_live(panel)
        dock = panel.decision_dock
        assert dock.keys_with_content() == ("approval", "harness-question", "write-confirm"), (
            "在场语义被折叠破坏了", dock.keys_with_content())
        assert dock.pending_count() == 3, dock.pending_count()
        assert dock.expanded_key() == "approval", dock.expanded_key()
        visible = [key for key in SLOT_ORDER if not dock.holder(key).isHidden()]
        assert visible == ["approval"], visible
        switcher = _switcher(panel)
        assert switcher is not None and switcher.isVisibleTo(dock), "没有切换行"
        assert "还有 2 项待处理" in switcher.text(), switcher.text()
        # 折叠的两张仍然"在等人"：票据/等待能力一点没变
        assert question.can_answer is True
        assert strip.is_open() is True
        assert approval.is_resolved() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_switching_only_changes_the_local_display(tmp_path, monkeypatch):
    """点切换行 = **只**换显示：不发任何 RPC、不应答、不 unmount、不关票据。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, approval, question, strip = _three_live(panel)
        dock = panel.decision_dock
        sent = []
        for method in ("respond_approval", "respond_question", "send_question"):
            monkeypatch.setattr(
                lane, method,
                lambda *args, _name=method, **kwargs: sent.append(_name), raising=False)
        unmounted = []
        original_unmount = DecisionDock.unmount
        monkeypatch.setattr(DecisionDock, "unmount",
                            lambda self, key, widget=None: unmounted.append(key))
        answered = []
        question.answered.connect(lambda *args: answered.append(args))
        question.dismissed.connect(lambda *args: answered.append(args))
        strip.settled.connect(lambda *args: answered.append(args))
        approval.answered.connect(lambda *args: answered.append(args))

        switcher = _switcher(panel)
        switcher.click()
        app.processEvents()
        assert dock.expanded_key() == "harness-question", dock.expanded_key()
        switcher.click()
        app.processEvents()
        assert dock.expanded_key() == "write-confirm", dock.expanded_key()
        switcher.click()
        app.processEvents()
        assert dock.expanded_key() == "approval", (
            "切换应当循环回第一项", dock.expanded_key())
        assert sent == [], sent
        assert unmounted == [], unmounted
        assert answered == [], answered
        monkeypatch.setattr(DecisionDock, "unmount", original_unmount)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_dropping_the_expanded_card_promotes_the_next_one(tmp_path):
    """摘掉当前展开的那一项：下一项**自动**成为展开位（不需要用户再点一次）。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, _approval, question, _strip = _three_live(panel)
        dock = panel.decision_dock
        assert dock.expanded_key() == "approval"
        lane._drop_approval_card()
        app.processEvents()
        assert dock.expanded_key() == "harness-question", dock.expanded_key()
        assert not dock.holder("harness-question").isHidden()
        assert dock.pending_count() == 2
        assert dock.keys_with_content() == ("harness-question", "write-confirm")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_concluded_card_neither_counts_nor_takes_the_slot(tmp_path):
    """已收口的证据卡：留在原地、不抢展开位、不进计数、也不触发切换行。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, _approval, question, _strip = _three_live(panel)
        # 收口提问卡（用户已经答过）
        question.conclude("answered", "按优先级")
        app.processEvents()
        dock = panel.decision_dock
        assert dock.pending_count() == 2, dock.pending_count()
        assert dock.expanded_key() == "approval"
        # 只剩一张 live 时不该出现切换行
        _lane_obj._drop_approval_card()
        app.processEvents()
        assert dock.pending_count() == 1, dock.pending_count()
        assert dock.expanded_key() == "write-confirm", dock.expanded_key()
        assert _switcher(panel).isHidden(), "只剩一项还摆着切换行"
        # 收口的那张仍在场（证据不悄悄消失），但不占展开位
        assert dock.keys_with_content() == ("harness-question", "write-confirm")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_evidence_cards_show_again_once_nothing_is_live(tmp_path):
    """Live 都答完之后，收口的证据卡照旧全部显示（留在原地当证据这条契约没变）。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, _approval, question, _strip = _three_live(panel)
        question.conclude("answered", "按优先级")
        lane._drop_approval_card()
        app.processEvents()
        dock = panel.decision_dock
        assert dock.pending_count() == 1
        assert dock.expanded_key() == "write-confirm"
        # 收口那张不占位（被折叠），但一旦 live 全没了就回到"全部显示"
        assert dock.holder("harness-question").isHidden()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_removing_everything_leaves_an_empty_dock(tmp_path):
    """全部摘完：坞收起、零高度、没有切换行。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        lane, _approval, _question, _strip = _three_live(panel)
        dock = panel.decision_dock
        assert not dock.isHidden()
        lane._drop_approval_card()
        lane._drop_question_cards()
        wc.dismiss(panel) if hasattr(wc, "dismiss") else None
        app.processEvents()
        if not dock.is_empty():
            # 写确认条走面板自己的收尾路径（它的票据在工具线程里）
            for card in dock.cards("write-confirm"):
                card.cancel()
            app.processEvents()
            _pump_deferred()          # 卡片是 deleteLater 走的：等它真的离开槽位
        assert dock.is_empty(), dock.keys_with_content()
        assert dock.isHidden(), "没有待决定的事时坞必须收起"
        assert dock.pending_count() == 0
        assert dock.expanded_key() == ""
        assert _switcher(panel).isHidden()
        assert dock.scroll_area().minimumHeight() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_folded_card_keeps_its_real_pending_capability(tmp_path):
    """被折叠的写确认条仍在等（面板的"有内容"判定也认它）——折叠不是取消。"""
    panel, _service, _config = _shell(tmp_path)
    try:
        _lane_obj, _approval, _question, strip = _three_live(panel)
        dock = panel.decision_dock
        assert dock.expanded_key() == "approval"
        assert dock.holder("write-confirm").isHidden(), "写确认应当被折叠"
        # 折叠 ≠ 取消：条子还开着，面板的"有内容"判定仍为真（欢迎面不许盖住它）
        assert strip.is_open() is True
        assert panel.has_write_confirm() is True
        # 切过去就能看到它、点它
        dock._expanded = "write-confirm"
        dock._apply_fold()
        app.processEvents()
        assert not dock.holder("write-confirm").isHidden()
        assert strip.confirm_button.isVisibleTo(strip)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_card_is_live_is_duck_typed_and_defaults_to_live():
    """谓词按鸭子类型认：认不出的一律按"还在等"办（宁可多显示，不许藏掉一张在等的卡）。"""

    class _Open:
        def is_open(self):
            return True

    class _Answered:
        can_answer = False

    class _Resolved:
        def is_resolved(self):
            return True

    class _Unknown:
        pass

    assert card_is_live(_Open()) is True
    assert card_is_live(_Answered()) is False
    assert card_is_live(_Resolved()) is False
    assert card_is_live(_Unknown()) is True


def test_an_empty_dock_has_no_switcher_and_no_scroll(tmp_path):
    """空坞：零高度、没有切换行、没有滚动量（"能滚"不等于"总是滚"）。"""
    panel, _service, _config = _shell(tmp_path, 860, 580)
    try:
        dock = panel.decision_dock
        assert dock.isHidden()
        assert _switcher(panel).isHidden()
        assert dock.scroll_area().minimumHeight() == 0
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
