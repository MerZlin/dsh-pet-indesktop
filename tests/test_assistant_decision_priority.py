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
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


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
