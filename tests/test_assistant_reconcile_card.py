# -*- coding: utf-8 -*-
"""D4.5-A1：面板上的「结果没核对」卡与核对动作（Qt offscreen，零真实进程）。

这张卡要证明三件事，缺一条就等于没做：

1. **点名**：待核对的是哪几件 operation（工具 + 目标 + operationId），以及它们属于
   哪个回合；不是一句"有 N 步结果未知"；
2. **确认动作**：不写"你核对到了什么"就点不动；三种回答里默认最保守的"仍未知"；
   提交时带的是这一件的 operationId 与它**自己的**回合（旧卡不能解冻新 turn）；
3. **解冻结果**：写完之后卡上只剩"记了什么 + 还有哪些事实仍未知"，而且不会出现
   "已验证/已成功"这种产品没资格说的话。

lanc 侧用桩助手的真实 `SessionProjection`（同一份折叠），所以"核对之后能继续"这一步
走的是产品真正的判据（`HarnessProjection.can_continue`），不是测试自己算的。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as proj  # noqa: E402
from pet.assistant import reconcile_card as card_mod  # noqa: E402
from pet.harness_client import projection as canonical  # noqa: E402

app = QApplication.instance() or QApplication([])

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}
OPERATION = "operation:o1"


def durable(category, payload, sequence, **identity_over):
    identity = dict(IDENTITY)
    identity.update(identity_over)
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": identity,
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def unknown_events(turn_id: str = "turn:t1", operation_id: str = OPERATION):
    over = {"turnId": turn_id}
    return [
        durable("tool_call", {
            "operationId": operation_id,
            "toolName": "exec.run",
            "toolImplementationVersion": "1",
            "argumentsDigest": "sha256:" + "a" * 64,
            "effectClass": "write",
            "target": {"targetKind": "file", "normalizedTarget": "C:/work/out.txt",
                       "versionState": "unknown"},
        }, 1, operationId=operation_id, **over),
        durable("operation_transition", {
            "operationId": operation_id, "fromState": "authorized", "toState": "started",
        }, 2, operationId=operation_id, **over),
        durable("tool_result", {
            "operationId": operation_id, "outcome": "outcome_unknown",
            "pairState": "audit_only", "summary": "the process died while running it",
        }, 3, operationId=operation_id, **over),
        durable("turn_terminal", {
            "turnId": turn_id, "terminalState": "failed",
            "reasonCodes": [{"code": "side_effect_unknown_unresolved",
                             "detail": "a started operation has no result"}],
            "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                           "executionQuiescent": False, "sideEffectUnknown": True},
            "pendingItems": [operation_id],
            "finalizationAttempts": 0,
        }, 4, **over),
    ]


def reconcile_event(sequence, *, resolved_state="committed", operation_id=OPERATION,
                    turn_id="turn:t1", note="the file is there"):
    return durable("operation_transition", {
        "operationId": operation_id,
        "fromState": "unknown",
        "toState": "reconciled",
        "reconcile": {
            "method": "manual_required",
            "resolvedState": resolved_state,
            "note": note,
            "reconcileOwner": "user",
            "attestation": "user_attested",
        },
    }, sequence, operationId=operation_id, turnId=turn_id)


def view_of(events):
    projection = proj.HarnessProjection()
    for event in events:
        projection.apply(event)
    return projection.snapshot()


# ---------------------------------------------------------------- 卡本身
def test_the_card_names_every_pending_operation():
    seen = []
    card = card_mod.ReconcileCard(
        None,
        pending=[{"operationId": OPERATION, "turnId": "turn:t1",
                  "toolName": "exec.run", "target": "C:/work/out.txt"}],
        on_reconcile=lambda item, state, note: seen.append((item, state, note)),
        on_dismiss=lambda: None,
    )
    try:
        assert "exec.run" in card.detail_label.text() or any(
            "exec.run" in label.text() for label in card.item_labels)
        assert any(OPERATION in label.text() for label in card.item_labels)
        assert any("C:/work/out.txt" in label.text() for label in card.item_labels)
        # 默认选最保守的那一档，产品不替用户猜。
        assert card.choice.currentData() == "unknown"
        # 没写说明就点不动：没有说明的确认不是证据。
        assert card.confirm_button.isEnabled() is False
        card.note_edit.setText("out.txt 在，1.2 KB")
        assert card.confirm_button.isEnabled() is True
        card.confirm_button.click()
        assert seen and seen[0][0]["operationId"] == OPERATION
        assert seen[0][1] == "unknown"
        assert seen[0][2] == "out.txt 在，1.2 KB"
    finally:
        card.deleteLater()


def test_the_card_turns_into_a_result_line_after_the_reconcile():
    card = card_mod.ReconcileCard(
        None,
        pending=[{"operationId": OPERATION, "turnId": "turn:t1", "toolName": "exec.run"}],
        on_reconcile=lambda item, state, note: None,
        on_dismiss=lambda: None,
    )
    try:
        card.show_result("已记录你对 operation:o1 的核对：已提交（用户自述，产品未验证）。")
        assert card.title_label.text() == "核对已记录"
        assert "用户自述" in card.detail_label.text()
        assert card.confirm_button.isVisible() is False
        assert card.note_edit.isVisible() is False
        assert "已验证" not in card.detail_label.text()
    finally:
        card.deleteLater()


# ---------------------------------------------------------------- lane 接线
class _FakePanel(QWidget):
    def __init__(self):
        super().__init__()
        self.conversation_body = QWidget(self)
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.states: list[str] = []
        self.config = None

    def _sync_empty_state(self):
        return None

    def _scroll_to_bottom(self, *, force: bool = True):
        return None

    def _scroll_to_bottom_soon(self):
        return None

    def _set_state(self, text, kind=""):
        self.states.append(str(text))

    def _current_session_id(self):
        return "session:s1"

    def refresh_sessions(self):
        return None


class _StubClient:
    """只做两件事：记下核对请求，把记录当成一条新 durable 事件喂给同一份投影。"""

    def __init__(self, events, *, fail: Exception | None = None):
        self._projection = canonical.SessionProjection()
        for event in events:
            self._projection.apply_durable(canonical.durable_from_envelope(event))
        self.calls: list[dict] = []
        self._fail = fail

    def projection(self, identity=None):
        return self._projection

    def reconcile_operation(self, identity, **kwargs):
        self.calls.append({"identity": identity, **kwargs})
        if self._fail is not None:
            raise self._fail
        self._projection.apply_durable(
            canonical.durable_from_envelope(reconcile_event(5, 
                resolved_state=kwargs["resolved_state"],
                operation_id=kwargs["operation_id"],
                turn_id=kwargs["turn_id"],
                note=kwargs.get("note") or "")))
        return {"kind": "reconcile", "operationId": kwargs["operation_id"],
                "turnId": kwargs["turn_id"], "resolvedState": kwargs["resolved_state"],
                "attestation": "user_attested", "eventId": "event:e5",
                "sequence": 5, "alreadyRecorded": False,
                "remainingUnknown": [], "unfrozen": True, "claimReleased": False}

    def repair_history(self, identity, *, from_sequence, max_pages=20):
        return self._projection.applied_sequence


def _lane_with(events, *, fail=None):
    panel = _FakePanel()
    lane = lane_mod.HarnessLane(panel)

    class _Assistant:
        def __init__(self):
            self._client = _StubClient(events, fail=fail)

        def client(self):
            return self._client

        def identity(self, session_id, *, branch_id="branch:main"):
            from pet.harness_client import SessionIdentity
            return SessionIdentity(profile_id="profile:p1", backend_id="backend:local-harness",
                                   session_id=session_id, branch_id=branch_id)

    lane._assistant = _Assistant()
    return panel, lane


def test_the_lane_shows_the_card_and_unfreezes_after_the_user_confirms():
    panel, lane = _lane_with(unknown_events())
    try:
        view = view_of(unknown_events())
        assert view.can_continue is False
        lane.last_view = view
        shown = lane._show_reconcile_card(view)
        assert shown is True
        card = lane._reconcile_card
        assert card is not None, "有待核对项时必须给出确认动作"
        card.note_edit.setText("out.txt 在，1.2 KB")
        assert lane.confirm_reconcile(
            {"operationId": OPERATION, "turnId": "turn:t1"}, "committed",
            "out.txt 在，1.2 KB") is True
        call = lane._assistant.client().calls[0]
        assert call["operation_id"] == OPERATION
        assert call["turn_id"] == "turn:t1", "核对必须绑定它自己那个回合"
        assert call["resolved_state"] == "committed"
        assert call["note"] == "out.txt 在，1.2 KB"
        # 解冻结果出现在卡上，而"仍未知"没有被抹掉（这里是"已提交"这一档）。
        assert lane.last_view.can_continue is True
        assert lane._reconcile_card is not None
        assert "用户自述" in lane._reconcile_card.detail_label.text()
        assert "已验证" not in lane._reconcile_card.detail_label.text()
        # 状态行说"可以继续"，但不说"已完成"。
        assert any("可以继续" in text for text in panel.states)
        assert not any("完成" in text and "已完成" in text for text in panel.states)
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()


def test_a_reconcile_that_says_unknown_keeps_the_fact_visible():
    panel, lane = _lane_with(unknown_events())
    try:
        lane.last_view = view_of(unknown_events())
        lane._show_reconcile_card(lane.last_view)
        assert lane.confirm_reconcile(
            {"operationId": OPERATION, "turnId": "turn:t1"}, "unknown",
            "看不到那个文件，判断不了") is True
        card = lane._reconcile_card
        assert card is not None
        text = card.detail_label.text()
        assert "仍未知" in text
        assert "用户自述" in text
        assert lane.last_view.can_continue is True
        assert OPERATION in lane.last_view.unknown_facts
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()


def test_a_refused_reconcile_is_reported_and_does_not_unfreeze():
    panel, lane = _lane_with(unknown_events(), fail=RuntimeError("not_attached"))
    try:
        lane.last_view = view_of(unknown_events())
        lane._show_reconcile_card(lane.last_view)
        assert lane.confirm_reconcile(
            {"operationId": OPERATION, "turnId": "turn:t1"}, "committed", "note") is False
        # 2026-11-23（#4 人话化）：卡上不再念异常原文，但也不许说"记下来了"——
        # 断言"没成功"这件事本身仍然成立（技术原文退到 tooltip/log）。
        said = lane._reconcile_card.detail_label.text()
        assert "没有记下来" in said or "没" in said, said
        assert "not_attached" not in said, said
        assert lane.last_view.can_continue is False, "没记下来就不许解冻"
        assert not any("可以继续" in text for text in panel.states)
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()


def test_opening_a_restarted_session_surfaces_the_reconcile_card():
    """重启之后：打开会话就能看到待核对项，而不是只有一段"历史"。"""
    panel, lane = _lane_with(unknown_events())
    try:
        view = view_of(unknown_events())
        lane.last_view = view
        assert lane._show_reconcile_card(view) is True
        assert lane._reconcile_card is not None
        # 没有待核对项时不留一张空卡。
        frozen = view_of(unknown_events() + [reconcile_event(5)])
        assert lane._show_reconcile_card(frozen) is False
        assert lane._reconcile_card is None
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
