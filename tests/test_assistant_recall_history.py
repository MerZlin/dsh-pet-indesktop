# -*- coding: utf-8 -*-
"""复审 P1：Harness 的多轮可见气泡与**历史分页**轮次都要有撤回入口。

R3 第一版只给"最新一条用户气泡"入口（历史分页与多轮都没有），复审 P1 指出这不够。本文件
钉住补齐后的口径：

1. **按顺序 + 正文逐字**把每一格可见的用户气泡绑到投影里的 `turn:…` 与它真实的锚点事件；
   三轮都在屏上时点第二轮就撤第二轮（第三轮与它的回答不进新 canonical——服务端按锚点切，
   这里断言发出去的正是第二轮的身份）；
2. **运行中的标签按目标回合判**，不默认最新：第三轮在跑，第一/第二轮仍是「编辑后重发」；
3. **错正文不绑**：序号蒙对、正文对不上，就不显示入口、一个请求都不发，并记下原因；
4. **历史分页**的轮次保留它自己的会话/分支/turn/锚点身份（同一条 `RecallAction` 与
   `message_recall`），核不准才隐藏并记原因；
5. 旧引擎那条路一个字节不变（只带产品消息 id，不带锚点/身份）。
"""

from __future__ import annotations

import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_history_ui as history_ui  # noqa: E402
from pet.assistant import message_recall as recall  # noqa: E402
from pet.assistant import recall_action  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.harness_client.identity import SessionIdentity  # noqa: E402
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 夹具
class _FakeLane:
    """Harness 协作对象的替身：只提供撤回要用的两件事（intents / 当前轮）。"""

    def __init__(self, intents=(), current="", session_id="session:h"):
        self._intents = tuple(intents)
        self._current = current
        self._recorded = {}
        self.branch = ""                     # 替身的"当前分支"（空 = 不参与核对）
        self.session_id = session_id

    def recall_intents(self):
        return self._intents

    def recall_turn_id(self):
        return self._current

    def harness_session_id(self):
        return self.session_id

    def restore_recent_on_startup(self) -> bool:
        """接管启动恢复（替身不自动导航，与真 lane 的"已接手"返回值同形）。"""
        return True

    # 面板刷新时会读的几个协作面（与撤回无关，给空值即可）
    def plan_items(self):
        return ()

    def record_turn(self, bubble, turn_id, *, session="session:h", branch=""):
        """替身也按真身份记：`(会话, 分支, turn:…)`（与真 lane 同一份形状）。"""
        self._recorded[bubble] = (session, branch, turn_id)

    def recall_turn_record(self, bubble):
        return self._recorded.get(bubble, ())

    def recall_turn_for(self, bubble):
        session, branch, turn_id = (self.recall_turn_record(bubble) + ("", "", ""))[:3]
        if not turn_id:
            return ""
        if session and self.session_id and session != self.session_id:
            return ""
        if branch and self.branch and branch != self.branch:
            return ""
        return turn_id

    turn = None
    last_view = None


def _intent(turn_id, event_id, text):
    return recall.Intent(turn_id=turn_id, event_id=event_id, text=text)


def _harness_panel(tmp_path, lane):
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", "pipe")
    if lane is not None:
        panel._harness_lane = lane
    return panel, service, cfg


def _user_bubble(panel, text):
    return next(b for b in panel._bubbles if b.role == "user" and b.text() == text)


def _hover(bubble, hovered=True):
    bubble.set_hovered(hovered)


def _dispatch_recorder(monkeypatch):
    seen: list = []

    def _recall_message(source, *, turn_id, anchor_event_id="", **kwargs):
        seen.append({"turn_id": turn_id, "anchor_event_id": anchor_event_id, **kwargs})
        return recall.RecallOutcome(recall.STATUS_OK, turn_id=turn_id, text="（替身）")

    monkeypatch.setattr(recall, "recall_message", _recall_message)
    monkeypatch.setattr(recall, "recall_old_engine",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("走错了引擎")))
    return seen


def _event(turn_id, event_id, preview):
    return types.SimpleNamespace(
        category="user_intent", event_id=event_id, sequence=2,
        identity=types.SimpleNamespace(turn_id=turn_id), payload={"preview": preview})


def _turn(turn_id, user_text, assistant_text="当时这么回"):
    return types.SimpleNamespace(
        turn_id=turn_id, user_text=user_text, assistant_text=assistant_text,
        reasoning="", tools=(), terminal_state="completed", reason_codes=(),
        # 与 `harness_sessions.Turn` 同形：历史轮可能没有记下事件（旧记录/只有投影），
        # 那时这一格不该有可跳转的消息 id，也不该让整页历史画不出来。
        user_event=None, assistant_event=None, verification_status="")


# ================================================================ 1. 三轮可见
def test_each_visible_harness_turn_binds_its_own_turn_and_anchor(tmp_path, monkeypatch):
    lane = _FakeLane(intents=(
        _intent("turn:1", "event:1", "第一轮的话"),
        _intent("turn:2", "event:2", "第二轮的话"),
        _intent("turn:3", "event:3", "第三轮的话"),
    ))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        for text in ("第一轮的话", "第二轮的话", "第三轮的话"):
            panel._add_bubble("user", text)
        second = _user_bubble(panel, "第二轮的话")
        _hover(second)
        assert second.recall_action.mode() == recall_action.MODE_COMPLETED

        seen = _dispatch_recorder(monkeypatch)
        second.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:2", seen
        assert seen[-1]["anchor_event_id"] == "event:2", seen

        third = _user_bubble(panel, "第三轮的话")
        _hover(third)
        third.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:3"
        assert seen[-1]["anchor_event_id"] == "event:3"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_running_label_follows_the_target_turn_not_the_latest(tmp_path, monkeypatch):
    lane = _FakeLane(intents=(
        _intent("turn:1", "event:1", "第一轮的话"),
        _intent("turn:2", "event:2", "第二轮的话"),
        _intent("turn:3", "event:3", "第三轮的话"),
    ), current="turn:3")
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        for text in ("第一轮的话", "第二轮的话", "第三轮的话"):
            panel._add_bubble("user", text)
        panel._active_request_id = "rid-3"          # 第三轮在飞（Harness：lane 说当前是 turn:3）
        first = _user_bubble(panel, "第一轮的话")
        second = _user_bubble(panel, "第二轮的话")
        third = _user_bubble(panel, "第三轮的话")
        _hover(first)
        assert first.recall_action.button.text() == recall_action.LABEL_COMPLETED, (
            "第三轮在跑，不代表第一轮是运行中")
        _hover(third)
        assert third.recall_action.button.text() == recall_action.LABEL_RUNNING

        seen = _dispatch_recorder(monkeypatch)
        _hover(second)
        second.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:2", "运行中也要按目标回合撤，不默认最新"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 2. 错正文不绑
def test_a_bubble_whose_text_does_not_match_the_projection_is_not_bound(tmp_path, monkeypatch):
    lane = _FakeLane(intents=(
        _intent("turn:1", "event:1", "投影里的第一句"),
        _intent("turn:2", "event:2", "投影里的第二句"),
    ))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        panel._add_bubble("user", "投影里的第一句")
        panel._add_bubble("user", "屏上被改过的第二句")
        odd = _user_bubble(panel, "屏上被改过的第二句")
        _hover(odd)
        assert odd.recall_action.mode() == recall_action.MODE_HIDDEN
        reason = odd.recall_action.hidden_reason()
        assert reason and ("正文" in reason or "对不上" in reason), reason

        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(odd).status == recall.STATUS_UNSUPPORTED
        assert seen == [], "没有绑定就一个请求都不许发"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3. 历史分页
def test_a_history_turn_keeps_its_own_session_branch_and_anchor(tmp_path, monkeypatch):
    lane = _FakeLane(intents=())
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        identity = SessionIdentity(profile_id="profile:h", backend_id="backend:h",
                                   session_id="session:h", branch_id="branch:hist")
        events = (_event("turn:h1", "event:h1", "历史上发错的一句"),)
        context = recall_action.history_context(identity, events)
        bubbles = history_ui.render_turn(panel, _turn("turn:h1", "历史上发错的一句"),
                                         recall=context)
        user_bubble = next(b for b in bubbles if b.role == "user")
        _hover(user_bubble)
        assert user_bubble.recall_action.mode() == recall_action.MODE_COMPLETED

        seen = _dispatch_recorder(monkeypatch)
        user_bubble.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:h1", seen
        assert seen[-1]["anchor_event_id"] == "event:h1", seen
        assert seen[-1].get("session_id") == "session:h", seen
        assert seen[-1].get("branch_id") == "branch:hist", seen
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_history_turn_without_a_matching_anchor_is_hidden_with_a_reason(tmp_path, monkeypatch):
    lane = _FakeLane(intents=())
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        identity = SessionIdentity(profile_id="profile:h", backend_id="backend:h",
                                   session_id="session:h", branch_id="branch:hist")
        events = (_event("turn:h1", "event:h1", "另一句"),)
        context = recall_action.history_context(identity, events)
        bubbles = history_ui.render_turn(panel, _turn("turn:h1", "历史里被改过的一句", ""),
                                         recall=context)
        user_bubble = next(b for b in bubbles if b.role == "user")
        _hover(user_bubble)
        assert user_bubble.recall_action.mode() == recall_action.MODE_HIDDEN
        assert user_bubble.recall_action.hidden_reason(), "隐藏必须能说出原因"

        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(user_bubble).status == recall.STATUS_UNSUPPORTED
        assert seen == []
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3b. 插话（steering）不参与 canonical
def test_a_steering_bubble_has_no_entry_and_does_not_shift_the_binding(tmp_path, monkeypatch):
    """复审 P1-2：插话也上屏成 role=user 气泡，但它**不是** canonical 用户消息。

    它不该有撤回入口，也不许占掉 canonical 顺序里的位置（否则原消息会被藏、或者被错绑）。
    """
    lane = _FakeLane(intents=(
        _intent("turn:1", "event:1", "第一轮的话"),
        _intent("turn:2", "event:2", "第二轮的话"),
    ))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        panel._add_bubble("user", "第一轮的话")
        panel._add_bubble("user", "第二轮的话")
        steering = panel._add_bubble("user", "顺便改成红色")
        recall_action.mark_non_canonical(steering, "插话不参与撤回")

        _hover(steering)
        assert steering.recall_action.mode() == recall_action.MODE_HIDDEN
        assert steering.recall_action.hidden_reason()

        second = _user_bubble(panel, "第二轮的话")
        _hover(second)
        assert second.recall_action.mode() == recall_action.MODE_COMPLETED, (
            "插话插在中间也不许把第二轮的绑定挤走")
        seen = _dispatch_recorder(monkeypatch)
        second.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:2"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_steering_bubble_with_the_same_text_does_not_steal_the_binding(tmp_path, monkeypatch):
    """插话与原文**同文**时，撤的必须是原来那一条（不是插话那一格）。"""
    lane = _FakeLane(intents=(
        _intent("turn:1", "event:1", "同一句话"),
    ))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        original = panel._add_bubble("user", "同一句话")
        steering = panel._add_bubble("user", "同一句话")
        recall_action.mark_non_canonical(steering, "插话不参与撤回")

        _hover(steering)
        assert steering.recall_action.mode() == recall_action.MODE_HIDDEN
        _hover(original)
        assert original.recall_action.mode() == recall_action.MODE_COMPLETED

        seen = _dispatch_recorder(monkeypatch)
        original.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:1"
        assert seen[-1]["anchor_event_id"] == "event:1"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_lane_marks_its_own_steering_bubble_non_canonical(tmp_path, monkeypatch):
    """产品回路：`HarnessLane.offer_steering()` 起的插话气泡自己就不带撤回入口。"""
    from pet.assistant.harness_lane import HarnessLane

    lane = _FakeLane(intents=(_intent("turn:1", "event:1", "第一轮的话"),), current="turn:1")
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    real_lane = HarnessLane(panel)
    real_lane.turn = types.SimpleNamespace(steer=lambda text: None)
    try:
        original = panel._add_bubble("user", "第一轮的话")
        panel.set_input_text("顺便改成红色")
        assert real_lane.offer_steering() is True
        steering = _user_bubble(panel, "顺便改成红色")

        _hover(steering)
        assert steering.recall_action.mode() == recall_action.MODE_HIDDEN
        assert "插话" in steering.recall_action.hidden_reason()

        _hover(original)
        assert original.recall_action.mode() == recall_action.MODE_COMPLETED, (
            "插话插进来之后，原来的那一格照样能撤")
        seen = _dispatch_recorder(monkeypatch)
        original.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:1"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3c. 正文证据（长文/空文）
def test_a_truncated_preview_still_binds_by_its_prefix(tmp_path, monkeypatch):
    """长消息的 `preview` 是 200 字截断（`pet-store/blob.rs` 的 `chars().take(200)`）：
    按前缀核验就该绑上，不能因为"不是完全相等"把正常长消息全藏了。"""
    long_text = "把这一段很长的需求逐条拆开：" + "细节" * 200
    preview = long_text[:200]
    lane = _FakeLane(intents=(_intent("turn:1", "event:1", preview),))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        bubble = panel._add_bubble("user", long_text)
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED, (
            bubble.recall_action.hidden_reason())
        seen = _dispatch_recorder(monkeypatch)
        bubble.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:1"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_message_without_a_preview_binds_by_its_recorded_turn_identity(tmp_path, monkeypatch):
    """>512 字节的消息在投影里**没有 preview**（`blob.rs`：超过 PREVIEW_LIMIT 就不给 preview）。
    这时靠提交时记下的真实身份绑；没有身份可依就隐藏，绝不猜。"""
    lane = _FakeLane(intents=(_intent("turn:1", "event:1", ""),))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        bubble = panel._add_bubble("user", "一条没有 preview 的长消息")
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_HIDDEN, (
            "没有正文证据也没有身份：不许绑")
        assert bubble.recall_action.hidden_reason()

        # 提交时记下的身份（lane 的真回路）一旦在，这一格就能绑上——**不靠猜**。
        lane.record_turn(bubble, "turn:1")
        bubble.recall_action.sync()
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED
        seen = _dispatch_recorder(monkeypatch)
        bubble.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:1"
        assert seen[-1]["anchor_event_id"] == "event:1"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_empty_text_on_both_sides_is_never_guessed(tmp_path, monkeypatch):
    """投影里没有正文、屏上也是空正文（附件-only）：一样不许靠序号猜。"""
    lane = _FakeLane(intents=(_intent("turn:1", "event:1", ""),
                              _intent("turn:2", "event:2", "")))
    panel, _service, _cfg = _harness_panel(tmp_path, lane)
    try:
        first = panel._add_bubble("user", "")
        second = panel._add_bubble("user", "")
        _hover(first)
        assert first.recall_action.mode() == recall_action.MODE_HIDDEN
        _hover(second)
        assert second.recall_action.mode() == recall_action.MODE_HIDDEN
        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(second).status == recall.STATUS_UNSUPPORTED
        assert seen == []
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3d. 登记的身份带 (会话, 分支)（复审 P1）
def _real_lane(panel, *, intents=(), session="session:a", branch="branch:main"):
    """真 `HarnessLane`（身份隔离的判据住在这里）+ 只替换"投影里有哪些轮"。"""
    from pet.assistant.harness_lane import HarnessLane

    lane = HarnessLane(panel)
    lane.harness_session_id = lambda: session            # 当前会话（判据左半边）
    lane.recall_intents = lambda: tuple(intents)        # 当前分支投影里有哪些轮
    _set_current_branch(panel.config, session, branch)
    panel._harness_lane = lane
    return lane


def _set_current_branch(config, session, branch) -> None:
    recall.remember_branch(config, session, branch)


def _record(lane, bubble, *, session, branch, turn_id):
    lane._remember_turn_bubble(
        bubble, types.SimpleNamespace(
            turn_id="4129a7e1c8b34f6d9a0e2c7b8d1f5a63",
            harness_turn_id=turn_id,
            identity=types.SimpleNamespace(session_id=session, branch_id=branch)))


def test_a_long_bubble_registered_in_another_session_is_not_bound(tmp_path, monkeypatch):
    """长消息在 A/A1 登记；切到 B/B1 之后这一格**不许**再用旧登记去撤（复审 P1）。"""
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", ""),
                                          _intent("turn:2", "event:2", "")),
                          session="session:b", branch="branch:b1")
        stale = panel._add_bubble("user", "一条没有 preview 的长消息")
        _record(lane, stale, session="session:a", branch="branch:a1", turn_id="turn:1")

        _hover(stale)
        assert stale.recall_action.mode() == recall_action.MODE_HIDDEN
        reason = stale.recall_action.hidden_reason()
        assert reason and ("会话" in reason or "分支" in reason), reason

        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(stale).status == recall.STATUS_UNSUPPORTED
        assert seen == [], "身份不属于当前会话：一个 RPC 都不许发"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_long_bubble_registered_on_the_old_branch_is_not_bound(tmp_path, monkeypatch):
    """同会话、撤回后换到 A2：A1 上登记的旧气泡不许在新分支上被当成 A2 的。"""
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", ""),),
                          session="session:a", branch="branch:a2")
        stale = panel._add_bubble("user", "一条没有 preview 的长消息")
        _record(lane, stale, session="session:a", branch="branch:a1", turn_id="turn:1")

        _hover(stale)
        assert stale.recall_action.mode() == recall_action.MODE_HIDDEN
        assert stale.recall_action.hidden_reason()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_same_turn_id_in_another_session_never_crosses(tmp_path, monkeypatch):
    """两个会话里出现**同一个 turn id**：身份仍按 (会话, 分支) 判，不许串。"""
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", "同一句话"),),
                          session="session:b", branch="branch:b1")
        stale = panel._add_bubble("user", "同一句话")
        _record(lane, stale, session="session:a", branch="branch:a1", turn_id="turn:1")

        _hover(stale)
        assert stale.recall_action.mode() == recall_action.MODE_HIDDEN
        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(stale).status == recall.STATUS_UNSUPPORTED
        assert seen == []
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_long_bubble_of_the_current_session_and_branch_still_binds(tmp_path, monkeypatch):
    """判据是"同时核对"，不是"一律不信"：当前会话+当前分支的长消息照样能撤。"""
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", ""),),
                          session="session:a", branch="branch:a1")
        bubble = panel._add_bubble("user", "一条没有 preview 的长消息")
        _record(lane, bubble, session="session:a", branch="branch:a1", turn_id="turn:1")

        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED, (
            bubble.recall_action.hidden_reason())
        seen = _dispatch_recorder(monkeypatch)
        bubble.recall_action.button.click()
        app.processEvents()
        assert seen[-1]["turn_id"] == "turn:1"
        assert seen[-1]["anchor_event_id"] == "event:1"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_long_bubble_is_not_bound_when_the_current_session_is_unknown(tmp_path, monkeypatch):
    """复审 P2：登记有会话、**当前** `harness_session_id()` 却是空 ⇒ 核不准，必须不绑。

    修前那一句是 `if session and current_session and session != current_session`：当前会话
    为空时整个比较被跳过，只要分支默认值相同就把旧 turn 还回去——于是这一格被当前投影
    解释、甚至撤错。判据必须是"两边都非空且逐字相等"。
    """
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        # 分支取**默认分支**：这样"当前会话为空"是唯一能让比较失败躲过去的那一维
        # （分支相同 → 分支判据放行 → 修的正是会话那一句）。
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", ""),),
                          session="session:a", branch="branch:main")
        bubble = panel._add_bubble("user", "一条没有 preview 的长消息")
        _record(lane, bubble, session="session:a", branch="branch:main", turn_id="turn:1")

        lane.harness_session_id = lambda: ""          # 当前会话读不到（切窗/正在换会话）
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_HIDDEN
        assert bubble.recall_action.hidden_reason()

        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(bubble).status == recall.STATUS_UNSUPPORTED
        assert seen == [], "身份核不准：一个 RPC 都不许发"

        # 也不许回落到"从末尾对齐"：把投影摆成能对齐的样子，仍然必须隐藏。
        assert lane.recall_intents() == (_intent("turn:1", "event:1", ""),)
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_HIDDEN, (
            "有登记但核不准时，不许悄悄改成按序号对齐")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_registration_without_a_session_is_not_a_valid_identity(tmp_path, monkeypatch):
    """登记里会话为空 ⇒ 它不是一条可用的身份（不拿"空"当通配符）。"""
    panel, _service, _cfg = _harness_panel(tmp_path, None)
    try:
        lane = _real_lane(panel, intents=(_intent("turn:1", "event:1", ""),),
                          session="session:a", branch="branch:a1")
        bubble = panel._add_bubble("user", "一条没有 preview 的长消息")
        _record(lane, bubble, session="", branch="branch:a1", turn_id="turn:1")

        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_HIDDEN
        seen = _dispatch_recorder(monkeypatch)
        assert recall_action.perform(bubble).status == recall.STATUS_UNSUPPORTED
        assert seen == []
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 4. 旧引擎不变
def test_the_old_engine_still_uses_the_message_id_and_no_anchor(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.set_input_text("把下载里的截图归档")
        panel.send_message()
        app.processEvents()
        rid = service.sent[-1][2]
        service.finished.emit(rid, "回答一")
        app.processEvents()
        asst_session.store(cfg).flush()

        bubble = _user_bubble(panel, "把下载里的截图归档")
        _hover(bubble)
        seen: dict = {}

        def _fake_old(source, *, turn_id="", **kwargs):
            seen.update({"turn_id": turn_id, **kwargs})
            return recall.RecallOutcome(recall.STATUS_OK, turn_id=turn_id, text="x")

        monkeypatch.setattr(recall, "recall_old_engine", _fake_old)
        bubble.recall_action.button.click()
        app.processEvents()
        expected = next(m.message_id for m in panel.session.messages if m.role == "user")
        assert seen["turn_id"] == expected
        assert "anchor_event_id" not in seen, "旧引擎不认锚点"
        assert "session_id" not in seen and "branch_id" not in seen
    finally:
        panel.deleteLater()
        _pump_deferred()
