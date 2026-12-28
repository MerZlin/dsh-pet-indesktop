"""P · 真实布局、编辑现场与页内保护。"""
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit, QScrollArea

from tests.test_assistant_decision_priority import _show_approval
from tests.test_assistant_goal_conversation import Owner, _wait_for_update, attest_identity_source
from tests.test_assistant_goal_waiting_review import WaitingReviewConnection
from tests.test_assistant_panel import _pump_deferred, _send, app


def mount_goal(p):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    owner = Owner()
    conn = WaitingReviewConnection()
    goal = GoalConversationCard(lambda: conn, lambda link: attest_identity_source(owner, link))
    p.activity_dock.set_widget('goals', goal)
    _wait_for_update(goal, goal.refresh)
    return goal


def edges(p, widget):
    x = widget.mapTo(p, QPoint()).x()
    return x, x + widget.width()
