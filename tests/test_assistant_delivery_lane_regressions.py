# -*- coding: utf-8 -*-
"""Astra DELIVERY D1 / D3 / D4 / D6 修前回归（真实 Qt 面板 + 真实 HarnessLane）。

对应 `.scratch/45-release/REVIEW-DELIVERY-ASTRA-20261215.md`：

* D1：线上 A 撤回在途切到线上 B（本地会话 id 未变），A 回执不得覆盖 B 编辑框/草稿；
  点击时绑定的线上 owner + epoch 才可接收写入，A 原话只落目标 owner（A 新分支）。
* D3：提问卡选项「继续」不得清掉独立同文草稿，卡片来源不写空稿；输入框答复只在提交
  revision 未变时清空，在途改过的输入保留。
* D4：子任务实时订阅按本 child 身份过滤同连接其他分支/父会话输出；取消或同 id 重开后
  旧订阅的迟到投递不得落到新行。
* D6：`note_recalled_branch` 后新 B 帧到达前，旧任务读计划不得构造 A 分支身份；同连接
  旧 A 历史 page 不得把后台身份带回 A；B 帧后按新分支清理；同分支 detached 子任务保留。

用例使用真实 `AssistantPanel` / `HarnessLane` / Qt 事件循环 / worker 线程；模型、传输、
远端验权与转录由进程内替身回答，不连真实 provider，不起 pet-harness 子进程，不跑全量
pytest / Cargo / commit。
"""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import composer_draft  # noqa: E402
from pet.assistant import draft_store  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import task_resume as task_resume_mod  # noqa: E402
from pet.assistant import task_tree  # noqa: E402
from pet.assistant import task_tree_view  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.chat import question_card as question_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessClient, SessionIdentity  # noqa: E402
from pet.harness_client.client import question_from_notification  # noqa: E402
from pet.harness_client.projection import DisplayUpdate, EventIdentity  # noqa: E402
from tests import test_assistant_ui_final_lane_async as lane_async  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = session_mod.BRANCH_DEFAULT

QUESTION = "question:delivery-d3"
TURN = "turn:delivery-d3"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    message_recall.reset_memory()
    message_recall.reset_in_flight()
    yield
    message_recall.reset_memory()
    message_recall.reset_in_flight()


def _make_panel(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    assert config.save() is True
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    lane = lane_mod.HarnessLane(panel)
    panel._harness_lane = lane
    return panel, lane, config, workspace


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


# ================================================================== D1
class _RecallClient:
    """线上 A 的撤回传输替身：recall 卡在 Event，直到嵌套事件循环里切到 B 并放行。"""

    profile_id = PROFILE
    backend_id = BACKEND
    instance_id = "instance:d1"
    instance_epoch = 1
    failure = None
    connection_usable = True

    def __init__(self) -> None:
        self.recall_entered = threading.Event()
        self.recall_release = threading.Event()
        self.recall_calls: list = []
        self.attached: list = []
        self.events = {
            "session:A": (SimpleNamespace(
                category="user_intent",
                event_id="event:intent1",
                identity=SimpleNamespace(turn_id="turn:t1"),
                sequence=2,
                payload={"preview": "A原话"},
            ),),
            "session:B": (),
        }

    def projection(self, identity):
        return SimpleNamespace(
            events=self.events.get(str(identity.session_id), ()),
            history_revision=(0, -1),
        )

    def recall(self, identity, *, anchor_event_id, turn_id, timeout=None):
        self.recall_calls.append((identity, anchor_event_id, turn_id))
        self.recall_entered.set()
        assert self.recall_release.wait(10), "D1 撤回屏障未被放行"
        return SimpleNamespace(
            status="forked", forked=True,
            cancel_requested=False, execution_quiescent=True, waited_ms=0,
            branch_id="branch:a-new", parent_branch_id=MAIN_BRANCH,
            from_turn_id=turn_id, forked_at_sequence=2,
            anchor={"eventId": anchor_event_id, "sequence": 2,
                    "turnId": turn_id, "contentDigest": ""},
            refusal=None, refusal_reason="", refusal_detail="",
            anchor_digest="",
        )

    def read_rewind(self, identity, turn_id):
        return {"entries": []}

    def attach(self, identity, **kwargs):
        self.attached.append((identity, dict(kwargs)))
        return SimpleNamespace(subscription_id="sub:recall")


class _RecallAssistant:
    """只替换远端验权/转录/传输的助手；保留真实面板与 lane。"""

    def __init__(self, client, config) -> None:
        self._client = client
        self.config = config

    def client(self):
        return self._client

    def identity(self, session_id, *, branch_id=MAIN_BRANCH):
        branch = str(branch_id or MAIN_BRANCH)
        return SessionIdentity(
            PROFILE, BACKEND, session_mod.session_token(session_id), branch)

    def _history_identity(self, session_id, *, client=None, branch_id=MAIN_BRANCH):
        return self.identity(session_id, branch_id=branch_id)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def close(self) -> None:
        return None


class _DraftWriteSpy:
    """记录草稿落盘归属与正文：断言 A 回执只写目标 owner，不碰 B。"""

    def __init__(self, monkeypatch) -> None:
        self.writes: list = []
        original = draft_store.DraftStore.write

        def recording(store, text, **kwargs):
            self.writes.append((store.owner_session_id, store.branch_id, str(text or "")))
            return original(store, text, **kwargs)

        monkeypatch.setattr(draft_store.DraftStore, "write", recording)


def test_d1_online_a_recall_receipt_does_not_overwrite_online_b_editor_or_draft(
        tmp_path, monkeypatch):
    panel, lane, config, _workspace = _make_panel(tmp_path)
    try:
        client = _RecallClient()
        assistant = _RecallAssistant(client, config)
        lane._assistant = assistant
        lane._history_pager = None
        monkeypatch.setattr(lane, "owns_session", lambda session_id, on_failure=None: True)
        monkeypatch.setattr(harness_sessions, "open_transcript",
                            lambda _assistant, session_id, **_kwargs: harness_sessions.TranscriptPage(
                                events=(), turns=(), view=None, high_watermark=0,
                                client=client,
                                identity=assistant.identity(session_id),
                                history_revision=(0, -1)))
        monkeypatch.setattr(message_recall, "_attachment_record",
                            lambda *_args, **_kwargs: (None, []))

        # 线上 B 已有一份已落盘草稿；切过去时会被恢复到编辑框。
        b_owner = ComposerOwner(session_mod.session_token("session:B"), MAIN_BRANCH)
        pre = composer_draft.store_for_owner(panel, b_owner).write("B已存稿")
        assert pre.ok, pre
        a_owner = ComposerOwner(session_mod.session_token("session:A"), MAIN_BRANCH)

        assert panel.select_session("session:A")
        local_id = panel.current_session_id()
        assert local_id and lane.harness_session_id() == "session:A"
        assert lane.composer_owner() == a_owner

        spy = _DraftWriteSpy(monkeypatch)
        driver = QTimer(panel)
        driver.setInterval(5)
        switch_results: list = []
        restored_texts: list = []
        switch_errors: list = []

        def switch_during_wait() -> None:
            if not client.recall_entered.is_set():
                return
            driver.stop()
            try:
                switch_results.append(panel.select_session("session:B"))
                restored_texts.append(panel.input_text())
                panel.set_input_text("B新稿")
                spy.writes.clear()  # 只观察 A 回执落地时的写入
            except BaseException as exc:  # noqa: BLE001 - 交回断言
                switch_errors.append(exc)
            finally:
                client.recall_release.set()

        driver.timeout.connect(switch_during_wait)
        driver.start()
        outcome = message_recall.recall_message(
            lane, turn_id="turn:t1", session_id="session:A",
            anchor_event_id="event:intent1")
        driver.stop()

        problems = []
        if switch_errors:
            problems.append(f"嵌套切换抛错：{switch_errors!r}")
        if switch_results != [True]:
            problems.append(f"等待期间切线上 B 失败：{switch_results!r}")
        if restored_texts != ["B已存稿"]:
            problems.append(f"切到 B 后没有恢复 B 自己的草稿：{restored_texts!r}")
        if panel.current_session_id() != local_id:
            problems.append(
                f"本地会话 id 不应变化：{local_id!r} -> {panel.current_session_id()!r}")
        if lane.harness_session_id() != session_mod.session_token("session:B"):
            problems.append(f"当前线上会话已被切走：{lane.harness_session_id()!r}")
        if lane.composer_owner() != b_owner:
            problems.append(f"当前编辑 owner 不是 B：{lane.composer_owner()!r}")
        if panel.input_text() != "B新稿":
            problems.append(
                f"A 回执覆盖了 B 编辑框：{panel.input_text()!r} "
                f"(recall text={outcome.text!r}, status={outcome.status!r})")
        b_read = composer_draft.store_for_owner(panel, b_owner).read()
        b_text = b_read.draft.text if b_read.ok and b_read.draft is not None else None
        if b_text != "B已存稿":
            problems.append(f"A 回执覆盖了 B 草稿：{b_text!r}")
        bad_writes = [item for item in spy.writes
                      if item[0] == b_owner.session_id and item[1] == b_owner.branch_id]
        if bad_writes:
            problems.append(f"A 回执向 B owner 写草稿：{bad_writes!r}")
        target_owner = ComposerOwner(a_owner.session_id, "branch:a-new")
        target_read = composer_draft.store_for_owner(panel, target_owner).read()
        target_text = (target_read.draft.text
                       if target_read.ok and target_read.draft is not None else None)
        if target_text != "A原话":
            problems.append(f"目标分支草稿未写入 A 原话：{target_text!r}")
        if not outcome.restored:
            problems.append(f"撤回没有成立：{outcome.status!r} / {outcome.reason!r}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


def test_d1_online_a_recall_receipt_does_not_overwrite_reopened_same_owner_epoch(
        tmp_path, monkeypatch):
    """同一线上 A 在等待期间经 B 重开后 epoch 已变：旧回执不得覆盖新编辑现场。"""
    panel, lane, config, _workspace = _make_panel(tmp_path)
    try:
        client = _RecallClient()
        assistant = _RecallAssistant(client, config)
        lane._assistant = assistant
        lane._history_pager = None
        monkeypatch.setattr(lane, "owns_session", lambda session_id, on_failure=None: True)
        monkeypatch.setattr(harness_sessions, "open_transcript",
                            lambda _assistant, session_id, **_kwargs: harness_sessions.TranscriptPage(
                                events=(), turns=(), view=None, high_watermark=0,
                                client=client,
                                identity=assistant.identity(session_id),
                                history_revision=(0, -1)))
        monkeypatch.setattr(message_recall, "_attachment_record",
                            lambda *_args, **_kwargs: (None, []))

        a_owner = ComposerOwner(session_mod.session_token("session:A"), MAIN_BRANCH)
        pre = composer_draft.store_for_owner(panel, a_owner).write("A旧草稿")
        assert pre.ok, pre
        assert panel.select_session("session:A")
        local_id = panel.current_session_id()
        click_epoch = panel._composer_epoch

        spy = _DraftWriteSpy(monkeypatch)
        driver = QTimer(panel)
        driver.setInterval(5)
        switch_results: list = []
        switch_errors: list = []

        def switch_away_and_back() -> None:
            if not client.recall_entered.is_set():
                return
            driver.stop()
            try:
                switch_results.append(panel.select_session("session:B"))
                switch_results.append(panel.select_session("session:A"))
                panel.set_input_text("A重开新稿")
                spy.writes.clear()
            except BaseException as exc:  # noqa: BLE001 - 交回断言
                switch_errors.append(exc)
            finally:
                client.recall_release.set()

        driver.timeout.connect(switch_away_and_back)
        driver.start()
        outcome = message_recall.recall_message(
            lane, turn_id="turn:t1", session_id="session:A",
            anchor_event_id="event:intent1")
        driver.stop()

        problems = []
        if switch_errors:
            problems.append(f"嵌套切换抛错：{switch_errors!r}")
        if switch_results != [True, True]:
            problems.append(f"等待期间线上切走再切回失败：{switch_results!r}")
        if panel._composer_epoch == click_epoch:
            problems.append("重开线上 A 没有推进 epoch，场景无效")
        if panel.current_session_id() != local_id:
            problems.append("本地会话 id 不应变化")
        if lane.harness_session_id() != session_mod.session_token("session:A"):
            problems.append(f"当前线上会话不是 A：{lane.harness_session_id()!r}")
        if panel.input_text() != "A重开新稿":
            problems.append(
                f"旧 epoch 回执覆盖了重开后的 A 编辑框：{panel.input_text()!r} "
                f"(recall text={outcome.text!r}, status={outcome.status!r})")
        a_read = composer_draft.store_for_owner(panel, a_owner).read()
        a_text = a_read.draft.text if a_read.ok and a_read.draft is not None else None
        if a_text != "A旧草稿":
            problems.append(f"旧 epoch 回执覆盖了重开后的 A 草稿：{a_text!r}")
        bad_writes = [item for item in spy.writes
                      if item[0] == a_owner.session_id and item[1] == a_owner.branch_id]
        if bad_writes:
            problems.append(f"旧回执向当前编辑 owner 写草稿：{bad_writes!r}")
        target_owner = ComposerOwner(a_owner.session_id, "branch:a-new")
        target_read = composer_draft.store_for_owner(panel, target_owner).read()
        target_text = (target_read.draft.text
                       if target_read.ok and target_read.draft is not None else None)
        if target_text != "A原话":
            problems.append(f"目标分支草稿未写入 A 原话：{target_text!r}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


# ================================================================== D3
class _SlowQuestionClient:
    failure = None

    def __init__(self) -> None:
        self.calls: list = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def respond_question(self, params):
        self.calls.append(dict(params))
        self.entered.set()
        assert self.release.wait(10), "D3 question.respond 未被放行"
        return SimpleNamespace(
            question_id=params["questionId"],
            question_revision=params["questionRevision"],
            resolved=True, late=False, answered_at="2026-12-15T00:00:00Z")


class _QuestionTurn:
    def __init__(self, client) -> None:
        self.client = client
        self.harness_turn_id = TURN
        self.identity = SessionIdentity(PROFILE, BACKEND, "session:d3", MAIN_BRANCH)
        self.turn_id = "product-" + TURN

    def close(self) -> None:
        return None

    def pending_approvals(self):
        return ()

    def cancel(self, **_kwargs):
        return SimpleNamespace(cancel_requested=True, quiescent=True)


def _question_params(**overrides):
    params = {
        "identity": {
            "profileId": PROFILE, "backendId": BACKEND,
            "sessionId": "session:d3", "branchId": MAIN_BRANCH,
            "turnId": TURN, "operationId": "operation:d3", "requestId": "request:d3",
        },
        "questionId": QUESTION,
        "questionRevision": 1,
        "question": "用哪种方式继续？",
        "options": ["继续", "停"],
        "defaultAnswer": "停",
        "operationId": "operation:d3",
        "requestId": "request:d3",
    }
    params.update(overrides)
    return params


def _mount_question(tmp_path, client):
    panel, lane, _config, _workspace = _make_panel(tmp_path)
    lane.turn = _QuestionTurn(client)
    lane.on_question(question_from_notification(_question_params()))
    _pump_deferred()
    card = lane.pending_question()
    assert card is not None
    return panel, lane, card


def _option_button(card, text):
    return next(button for button in card.findChildren(question_mod.QPushButton)
                if button.objectName() == question_mod.OPTION_OBJECT and button.text() == text)


def test_d3_card_option_does_not_clear_independent_same_text_draft(tmp_path, monkeypatch):
    panel, lane, card = _mount_question(tmp_path, _SlowQuestionClient())
    client = lane.turn.client
    try:
        spy = _DraftWriteSpy(monkeypatch)
        panel.set_input_text("继续")
        assert panel._stash_draft()
        owner = panel._composer_owner()
        before = composer_draft.store_for_owner(panel, owner).read()
        assert before.ok and before.draft.text == "继续"
        spy.writes.clear()

        _option_button(card, "继续").click()
        assert client.entered.wait(2), "点击卡片选项没有进入 worker"
        client.release.set()
        assert wait_for_qt(lambda: card.status == question_mod.STATUS_ANSWERED, 5), (
            card.hint_text())

        problems = []
        if panel.input_text() != "继续":
            problems.append(f"卡片答案清掉了同文独立草稿：{panel.input_text()!r}")
        after = composer_draft.store_for_owner(panel, owner).read()
        after_text = after.draft.text if after.ok and after.draft is not None else None
        if after_text != "继续":
            problems.append(f"卡片答案把独立草稿改掉/清掉了：{after_text!r}")
        empty_writes = [item for item in spy.writes if item[2] == ""]
        if empty_writes:
            problems.append(f"卡片来源写了空稿：{empty_writes!r}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


def test_d3_input_answer_keeps_text_edited_while_revision_changed(tmp_path):
    panel, lane, card = _mount_question(tmp_path, _SlowQuestionClient())
    client = lane.turn.client
    try:
        panel.set_input_text("继续")
        submitted_revision = panel.input.document().revision()
        panel.send_message()
        assert client.entered.wait(2), "输入框答复没有进入 worker"
        assert client.calls[0]["answer"] == "继续"

        panel.set_input_text("继续  ")
        assert panel.input.document().revision() != submitted_revision
        client.release.set()
        assert wait_for_qt(lambda: card.status == question_mod.STATUS_ANSWERED, 5), (
            card.hint_text())

        problems = []
        if panel.input_text() != "继续  ":
            problems.append(
                f"在途改过的输入仍被成功回执清空：{panel.input_text()!r}")
        assert not problems, "\n".join(problems)
    finally:
        _release(panel)


def test_d3_input_answer_clears_unchanged_submission(tmp_path):
    """设计边界守卫：从输入框提交且内容/revision 未变时，成功回执仍应清空。"""
    panel, lane, card = _mount_question(tmp_path, _SlowQuestionClient())
    client = lane.turn.client
    try:
        panel.set_input_text("继续")
        panel.send_message()
        assert client.entered.wait(2)
        client.release.set()
        assert wait_for_qt(lambda: card.status == question_mod.STATUS_ANSWERED, 5), (
            card.hint_text())
        assert panel.input_text() == "", panel.input_text()
    finally:
        _release(panel)


# ================================================================== D4
def _real_harness_client():
    client = HarnessClient(None, profile_id=PROFILE, backend_id=BACKEND)
    client.attach_calls = []
    client.detach_calls = []

    def attach(identity, **kwargs):
        client.attach_calls.append((identity, dict(kwargs)))
        return SimpleNamespace(subscription_id="sub:child")

    def detach(subscription_id, *, reason="idle"):
        client.detach_calls.append((subscription_id, reason))
        return {}

    client.attach = attach
    client.detach = detach
    return client


def _subscriber_count(client) -> int:
    return len(client._disconnect_notifications._subscribers)


def _display(session_id: str, branch_id: str, text: str) -> DisplayUpdate:
    return DisplayUpdate(
        identity=EventIdentity(
            PROFILE, BACKEND, session_id, branch_id, "instance:d4", 1,
            turn_id="turn:child"),
        stream="assistant_text", revision=1, covers_from_revision=0,
        mode="append", text=text, complete=False)


def _child_view_c():
    return SimpleNamespace(
        child_identity=("session:child", "branch:c"),
        tool_calls=(), tool_calls_known=True,
        tool_time_spent_ms=0, tool_calls_truncated=False)


def _drain_qt() -> None:
    for _ in range(10):
        app.processEvents()


def test_d4_child_live_filters_other_branch_and_parent_output(tmp_path):
    panel, lane, _config, _workspace = _make_panel(tmp_path)
    client = _real_harness_client()
    lane._assistant = lane_async._LazyAssistant(client)
    received: list = []
    teardown = lane._subscribe_child_live(_child_view_c(), received.append)
    try:
        assert wait_for_qt(lambda: _subscriber_count(client) == 1, 5), "child 订阅未建立"
        client._publish(_display("session:child", "branch:c", "child-c"))
        client._publish(_display("session:child", "branch:other", "child-other"))
        client._publish(_display("session:parent", "branch:p", "parent-p"))
        _drain_qt()
        problems = []
        if received != ["child-c"]:
            problems.append(
                "child 实时摘要混入其他分支/父会话输出："
                f"{received!r}（期望只收 ['child-c']）")
        assert not problems, "\n".join(problems)
    finally:
        if callable(teardown):
            teardown()
        wait_for_qt(lambda: _subscriber_count(client) == 0, 3)
        _release(panel)


def _expanded_child_row(tmp_path):
    panel, lane, _config, _workspace = _make_panel(tmp_path)
    client = _real_harness_client()
    lane._assistant = lane_async._LazyAssistant(client)
    host = QWidget()
    subtask_panel = task_tree_view.SubtaskPanel(
        host,
        child_reader=lambda _task_id: _child_view_c(),
        child_live=lane._subscribe_child_live)
    subtask_panel.show_rows(
        task_tree.fold([lane_async._spawn_row()]), refs={}, parent_terminal=False)
    row = subtask_panel.row_widgets()[0]
    row.toggle()
    assert wait_for_qt(lambda: bool(client.attach_calls), 5), "child attach 未发起"
    assert wait_for_qt(lambda: _subscriber_count(client) == 1, 5), "child 订阅未建立"
    return panel, lane, host, row, client


def test_d4_cancelled_and_reopened_child_ignores_old_subscription_delivery(
        tmp_path):
    panel, _lane, host, row, client = _expanded_child_row(tmp_path)
    try:
        subscribers = tuple(client._disconnect_notifications._subscribers.values())
        assert subscribers, "没有可捕获的旧订阅回调"
        old_callback = subscribers[0].callback

        # 收起：退订并按代次收口；随后再展开同一条 child（同 id）。
        row.toggle()
        assert wait_for_qt(lambda: _subscriber_count(client) == 0, 5), "收起后订阅仍在"
        assert wait_for_qt(lambda: bool(client.detach_calls), 5), "收起后未 detach"
        row.toggle()
        assert wait_for_qt(
            lambda: len(client.attach_calls) >= 2 and _subscriber_count(client) == 1, 5), (
            "同 id 重开后的新订阅未建立")

        client._publish(_display("session:child", "branch:c", "新订阅输出"))
        _drain_qt()
        assert wait_for_qt(lambda: row.live_text() == "新订阅输出", 5), row.live_text()

        # 旧订阅在取消/重开前已在途的回调此刻才落地：不得写进同 id 的新行。
        old_callback(_display("session:child", "branch:c", "旧订阅迟到"))
        _drain_qt()
        problems = []
        if row.live_text() != "新订阅输出":
            problems.append(
                f"收起/同 id 重开后旧订阅投递落到新行：{row.live_text()!r}")
        assert not problems, "\n".join(problems)
    finally:
        host.close()
        _release(panel)


# ================================================================== D6
TASK = lane_async.TASK


def test_d6_note_recalled_branch_blocks_old_branch_task_read_and_stale_pager(
        tmp_path):
    panel, lane, config, client, online = lane_async._f09_fixture(tmp_path)
    try:
        branch_a = "branch:d6-a"
        branch_b = "branch:d6-b"
        identity_a = SessionIdentity(
            lane_async.PROFILE, lane_async.BACKEND, online, branch_a)
        identity_b = SessionIdentity(
            lane_async.PROFILE, lane_async.BACKEND, online, branch_b)
        client.children[(branch_a, "turn:t1")] = [
            lane_async._task_info(TASK, turn="turn:t1", detached=True)]
        lane.turn = lane_async._turn("turn:t1", identity_a, client)
        lane._sync_task_tree(lane_async._view(
            online, branch_a, "turn:t1",
            tools=(lane_async._spawn_row(TASK, turn="turn:t1"),)))
        assert lane_async._wait_task_reads(lane), "分支 A 首次 task.list 未收口"
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, 5)

        assert lane._selected_branch(online) == branch_a
        epoch_before_recall = lane._task_read_epoch
        assert message_recall.remember_branch(config, online, branch_b)
        lane.note_recalled_branch(online, "turn:t1", branch_b)
        assert lane._selected_branch(online) == branch_b

        problems = []
        # 新 B 帧尚未到达：旧任务读不得构造 A 分支身份 / 向 A 发 task.read。
        client.read_calls.clear()
        plan = lane._child_read_plan(TASK)
        plan_identity = plan.args[1] if len(getattr(plan, "args", ())) > 1 else None
        if (plan_identity is not None
                and getattr(plan_identity, "branch_id", "") == branch_a):
            problems.append(
                f"note_recalled_branch 后旧任务仍构造 A 读计划：{plan_identity!r}")
        try:
            lane._read_child_task(TASK)
        except Exception:  # noqa: BLE001 - 修复后可 fail-closed 不读，不抛也可
            pass
        old_reads = [
            (identity.branch_id, task_id, turn_id)
            for identity, task_id, turn_id, _gui in client.read_calls
            if getattr(identity, "branch_id", "") == branch_a]
        if old_reads:
            problems.append(f"note_recalled_branch 后仍按 A 构造旧 task.read：{old_reads!r}")

        # 旧 A 历史 pager（同连接、同会话、无在途刷新）不得把后台身份带回 A。
        without_pager = lane._background_local_identity(online, client=client)
        if without_pager is None or without_pager.branch_id != branch_b:
            problems.append(f"无 pager 时后台身份不是 B：{without_pager!r}")
        lane._history_pager = SimpleNamespace(
            client=client, identity=identity_a, _refresh=None)
        with_pager = lane._background_local_identity(online, client=client)
        if with_pager is not None and with_pager.branch_id == branch_a:
            problems.append(f"旧 A pager 把后台身份带回 A：{with_pager!r}")
        elif with_pager != without_pager:
            problems.append(
                f"旧 A pager 改变了后台身份：{with_pager!r} != {without_pager!r}")
        lane._history_pager = None

        # B 帧到达后按新分支清理旧行并作废旧读取代次（重置可发生在 note 或 B 帧，均须推进）。
        lane.turn = lane_async._turn("turn:t2", identity_b, client)
        client.list_calls.clear()
        lane._sync_task_tree(lane_async._view(
            online, branch_b, "turn:t2", tools=()))
        assert lane_async._wait_task_reads(lane), "分支 B 切换后的读取未收口"
        if TASK in lane._task_rows:
            problems.append(f"B 帧后仍保留 A 任务行：{list(lane._task_rows)!r}")
        tree_ids = ({row.task_id for row in lane._task_tree.rows()}
                    if lane._task_tree is not None else set())
        if TASK in tree_ids:
            problems.append(f"B 帧后任务树仍画 A 行：{sorted(tree_ids)!r}")
        if lane._task_read_epoch <= epoch_before_recall:
            problems.append(
                f"note_recalled_branch/B 帧后旧读取代次未作废："
                f"{epoch_before_recall} -> {lane._task_read_epoch}")
        old_lists = [
            (identity.branch_id, turn_id)
            for identity, turn_id, _gui in client.list_calls
            if getattr(identity, "branch_id", "") == branch_a]
        if old_lists:
            problems.append(f"B 帧后仍按旧分支 A 续读：{old_lists!r}")
        assert not problems, "\n".join(problems)
    finally:
        lane_async._release(panel)


def test_d6_detached_child_same_branch_survives_next_turn(tmp_path):
    """设计边界守卫：同一分支内 detached 子任务跨父回合保留并按原父身份续读。"""
    panel, lane, _config, client, online = lane_async._f09_fixture(tmp_path)
    try:
        branch = "branch:d6-same"
        identity = SessionIdentity(
            lane_async.PROFILE, lane_async.BACKEND, online, branch)
        client.children[(branch, "turn:t1")] = [
            lane_async._task_info(TASK, turn="turn:t1", detached=True)]
        lane.turn = lane_async._turn("turn:t1", identity, client)
        lane._sync_task_tree(lane_async._view(
            online, branch, "turn:t1",
            tools=(lane_async._spawn_row(TASK, turn="turn:t1"),)))
        assert lane_async._wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, 5)

        lane._sync_task_tree(lane_async._view(
            online, branch, "turn:t1",
            tools=(lane_async._spawn_row(TASK, turn="turn:t1"),),
            terminal=True))
        assert lane_async._wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, 5), (
            "同分支父回合终态把 detached 子任务收掉了")
        assert lane._task_tree.rows()[0].status == "running"

        client.list_calls.clear()
        lane.turn = lane_async._turn("turn:t2", identity, client)
        lane._sync_task_tree(lane_async._view(
            online, branch, "turn:t2", tools=()))
        assert lane_async._wait_task_reads(lane)
        assert wait_for_qt(
            lambda: lane._task_tree is not None
            and TASK in {row.task_id for row in lane._task_tree.rows()}, 5)
        parent = lane._child_parents.get(TASK)
        assert parent is not None and parent[1] == "turn:t1", parent
        assert parent[0] is not None and parent[0].branch_id == branch, parent
        assert any(
            identity.branch_id == branch and turn_id == "turn:t1"
            for identity, turn_id, _gui in client.list_calls), client.list_calls
    finally:
        lane_async._release(panel)


# ================================================================== P1-01
def _track_old_task_worker(monkeypatch):
    events = {"worker": threading.Event(), "delivered": threading.Event()}
    original_rows = lane_mod._task_rows_offthread

    def tracked_rows(*args, **kwargs):
        try:
            return original_rows(*args, **kwargs)
        finally:
            events["worker"].set()

    original_deliver = lane_mod.offthread.deliver

    def tracked_deliver(*args, **kwargs):
        try:
            return original_deliver(*args, **kwargs)
        finally:
            events["delivered"].set()

    monkeypatch.setattr(lane_mod, "_task_rows_offthread", tracked_rows)
    monkeypatch.setattr(lane_mod.offthread, "deliver", tracked_deliver)
    return events


def _wait_old_worker_and_gui_delivery(events):
    assert wait_for_qt(events["worker"].is_set, 10), "旧 task.list worker 没有真正退场"
    assert wait_for_qt(events["delivered"].is_set, 10), "旧 worker 没有走完 GUI 投递路径"
    drained = []
    QTimer.singleShot(0, lambda: drained.append(True))
    assert wait_for_qt(lambda: bool(drained), 5), "旧 GUI 投递没有被事件循环排空"


def _assert_child_actions_refused(lane, client):
    before = (len(client.read_calls), len(client.cancel_calls), len(client.resume_calls))
    with pytest.raises(RuntimeError, match="没有可核对的原父回合"):
        lane._read_child_task(TASK)
    cancel = lane._on_child_cancel(TASK)
    assert cancel.accepted is False and cancel.refused is True
    assert "没有可停止的子任务" in cancel.note, cancel
    resume = lane._on_child_resume(TASK)
    assert not getattr(resume, "running", False)
    assert resume.note == task_resume_mod.NO_LIVE_TURN_TEXT, resume
    after = (len(client.read_calls), len(client.cancel_calls), len(client.resume_calls))
    assert after == before, (
        f"B 中仍能按 A 的旧身份读/停/续派发子任务：before={before} after={after}")


class _GatedTaskClient(lane_async._TaskClient):
    """一个可卡住的 `task.list`：命中断言前先立 Event，由测试放行旧 ACK。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.list_entered = threading.Event()
        self.list_release = threading.Event()

    def list_tasks(self, identity, *, turn_id=""):
        self.list_entered.set()
        assert self.list_release.wait(10), "task.list 闸门没有被放行"
        return super().list_tasks(identity, turn_id=turn_id)


def test_p1_01_new_session_retires_old_task_reads_rows_and_live_subscription(
        tmp_path, monkeypatch):
    panel, lane, config, _workspace = lane_async._make_panel(tmp_path)
    worker_events = _track_old_task_worker(monkeypatch)
    online = lane.harness_session_id()
    client = _GatedTaskClient(session_id=online)
    lane._assistant = lane_async._TaskAssistant(client, config)
    lane._history_pager = None
    lane._task_read_interval = 0.0
    lane.session_metas = lambda: []
    subscribed: list = []
    torn_down: list = []

    def fake_live(view, _on_text):
        subscribed.append(view)

        def teardown():
            torn_down.append(True)
        return teardown

    lane._subscribe_child_live = fake_live
    try:
        client.children[(MAIN_BRANCH, "turn:t1")] = [
            lane_async._task_info(TASK, turn="turn:t1", detached=True)]
        view = lane_async._view(
            online, MAIN_BRANCH, "turn:t1",
            tools=(lane_async._spawn_row(TASK, turn="turn:t1"),))
        lane._sync_task_tree(view)
        assert client.list_entered.wait(10), "旧 task.list 没有在飞"
        assert wait_for_qt(
            lambda: lane._task_tree is not None and lane._task_tree.row_widgets(), 5)
        row = lane._task_tree.row_widgets()[0]
        row.toggle()
        assert wait_for_qt(lambda: bool(subscribed), 5), "前置：A 的实时订阅没有建立"

        epoch_before = lane._task_read_epoch
        panel.new_session()                       # 真实新建入口；B 不会有任何帧
        problems = []
        if lane._task_view is not None:
            problems.append("切离 A 后仍保留旧 _task_view")
        if lane._task_rows or lane._task_lists or lane._child_parents:
            problems.append(
                f"切离 A 后旧任务状态仍在：rows={lane._task_rows!r} "
                f"lists={list(lane._task_lists)!r} parents={lane._child_parents!r}")
        if lane._task_tree is not None:
            problems.append("切离 A 后任务树仍在坞里")
        if lane._task_read_epoch <= epoch_before:
            problems.append(
                f"切离 A 未作废旧读取代次：{epoch_before} -> {lane._task_read_epoch}")
        if not torn_down:
            problems.append("切离 A 未退订已展开子任务的实时订阅")
        assert not problems, "; ".join(problems)

        worker_events["worker"].clear()
        worker_events["delivered"].clear()
        client.list_release.set()
        _wait_old_worker_and_gui_delivery(worker_events)
        assert wait_for_qt(lambda: not lane._task_read_busy, 10), "旧读取没有收口"
        assert lane._task_lists == {}, f"旧 ACK 写进 B 的任务缓存：{lane._task_lists!r}"
        assert lane._task_rows == {} and lane._task_tree is None
        _assert_child_actions_refused(lane, client)
    finally:
        client.list_release.set()
        lane_async._release(panel)


def test_p1_01_sidebar_switch_drops_old_task_ack_without_a_b_frame(
        tmp_path, monkeypatch):
    panel, lane, config, _workspace = lane_async._make_panel(tmp_path)
    worker_events = _track_old_task_worker(monkeypatch)
    lane.session_metas = lambda: []
    try:
        first = panel.current_session_id()
        assert first and panel.store.save(panel.session)
        panel.new_session()
        second = panel.current_session_id()
        assert second and second != first and panel.store.save(panel.session)
        panel.store.flush()
        assert panel.select_session(first)
        online = lane.harness_session_id()
        client = _GatedTaskClient(session_id=online)
        lane._assistant = lane_async._TaskAssistant(client, config)
        lane._history_pager = None
        lane._task_read_interval = 0.0
        client.children[(MAIN_BRANCH, "turn:t1")] = [
            lane_async._task_info(TASK, turn="turn:t1", detached=True)]
        lane._sync_task_tree(lane_async._view(
            online, MAIN_BRANCH, "turn:t1",
            tools=(lane_async._spawn_row(TASK, turn="turn:t1"),)))
        assert client.list_entered.wait(10), "旧 task.list 没有在飞"
        assert wait_for_qt(
            lambda: lane._task_tree is not None and lane._task_tree.rows(), 5)
        panel.refresh_sessions()
        row = panel._row_of_session(second)
        assert row >= 0
        epoch_before = lane._task_read_epoch
        panel.session_list.setCurrentRow(row)     # 真实侧栏切换
        assert panel.current_session_id() == second, "侧栏没有切到 B"

        problems = []
        if lane._task_view is not None or lane._task_tree is not None:
            problems.append("侧栏切到 B 后仍保留 A 的任务视图/树")
        if lane._task_rows or lane._task_lists or lane._child_parents:
            problems.append("侧栏切到 B 后仍保留 A 的任务行/原父映射/列表缓存")
        if lane._task_read_epoch <= epoch_before:
            problems.append("侧栏切到 B 未作废旧读取代次")
        assert not problems, "; ".join(problems)

        worker_events["worker"].clear()
        worker_events["delivered"].clear()
        client.list_release.set()
        _wait_old_worker_and_gui_delivery(worker_events)
        assert wait_for_qt(lambda: not lane._task_read_busy, 10)
        assert lane._task_lists == {}, "B 零帧时旧的 A 列表 ACK 仍写进了任务缓存"
        assert lane._task_rows == {} and lane._task_tree is None
        _assert_child_actions_refused(lane, client)
    finally:
        lane_async._release(panel)


def test_p1_03_sidebar_refresh_runs_online_list_off_gui_with_heartbeat(tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    client = _RecallClient()
    assistant = _RecallAssistant(client, config)
    assistant.workspace = str(workspace)
    lane._assistant = assistant
    discover = _StageRPC()

    def slow_discover(*_args, **_kwargs):
        return discover.run(
            "session.list",
            (harness_sessions.HarnessSessionMeta(session_id="session:B", title="线上 B"),))

    monkeypatch.setattr(harness_sessions, "discover", slow_discover)
    try:
        driver = _HeartbeatDriver(panel, [(discover.entered, discover.release)])
        with driver:
            panel.refresh_sessions()
        problems = []
        if driver.blocked:
            problems.append(f"侧栏刷新阻塞了 GUI 事件循环：{driver.blocked!r}")
        if len(driver.ticks) < 3:
            problems.append(f"侧栏刷新期间 GUI 定时器没有持续打点：{len(driver.ticks)}")
        if not discover.calls or any(row["gui"] for row in discover.calls):
            problems.append(f"session.list 仍在 GUI 线程执行：{discover.calls!r}")
        if panel._row_of_session("session:B") < 0:
            problems.append("刷新后的侧栏没有包含线上 B")
        assert not problems, "; ".join(problems)
    finally:
        lane_async._release(panel)


# ================================================================== P1-02
class _SubmitCountingAssistant(_RecallAssistant):
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, client, config):
        super().__init__(client, config)
        self.workspace = ""
        self.submitted: list = []

    def submit_turn(self, text, **kwargs):
        self.submitted.append((str(text), dict(kwargs)))
        raise RuntimeError("空白借用会话不应提交")


def _p1_02_fixture(tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    local = panel.current_session_id()
    from pet.chat.models import ChatMessage

    panel.session.custom_title = "本地 P 标题"
    panel.session.messages = [ChatMessage(
        "user", "LOCAL-P-UNIQUE-MARKER 请重发这句", message_id="local-turn-1")]
    assert panel.store.save(panel.session)
    panel.store.flush()
    client = _RecallClient()
    assistant = _SubmitCountingAssistant(client, config)
    assistant.workspace = str(workspace)
    lane._assistant = assistant
    lane._history_pager = None
    monkeypatch.setattr(lane, "owns_session",
                        lambda session_id, on_failure=None: str(session_id) == "session:B")
    monkeypatch.setattr(
        harness_sessions, "open_transcript",
        lambda _assistant, session_id, **_kwargs: harness_sessions.TranscriptPage(
            events=(), turns=(), view=None, high_watermark=0,
            client=client, identity=assistant.identity(session_id),
            history_revision=(0, -1)))
    assert panel.select_session("session:B")
    assert panel.current_session_id() == local
    return panel, lane, config, workspace, local, assistant


def _service_sent(panel):
    return list(getattr(getattr(panel, "service", None), "sent", ()) or ())


def test_p1_02_blank_borrowed_b_retry_never_reuses_local_p_text_or_submits(
        tmp_path, monkeypatch):
    panel, lane, _config, _workspace, _local, assistant = _p1_02_fixture(tmp_path, monkeypatch)
    try:
        assert lane.harness_session_id() == "session:B"
        panel.set_input_text("/retry")
        panel.send_message()
        assert panel.retry_last_turn() is False
        assert assistant.submitted == [], (
            f"空白 B 的 /retry 提交了本地 P 的正文：{assistant.submitted!r}")
        assert _service_sent(panel) == [], "不应落到旧引擎发送"
    finally:
        _release(panel)


def test_p1_02_blank_borrowed_b_undo_never_falls_back_to_local_p_snapshot(
        tmp_path, monkeypatch):
    from pet.assistant import turn_rewind

    panel, lane, config, workspace, local, _assistant = _p1_02_fixture(tmp_path, monkeypatch)
    target = workspace / "p-undo.txt"
    target.write_text("before\n", encoding="utf-8")
    panel.session.messages[0].message_id = "local-turn-1"
    rewind = turn_rewind.TurnRewind(config, local, "local-turn-1")
    assert rewind.enabled
    assert rewind.capture([target]).ok, "前置：本地 P 的改前快照没有拍成"
    target.write_text("after\n", encoding="utf-8")
    assert rewind.settle([target]).ok
    rewind.close()
    try:
        panel.set_input_text("/undo")
        panel.send_message()
        problems = []
        if panel._confirm_pending is not None or panel.pending_confirmation_dialog() is not None:
            problems.append("空白 B 的 /undo 仍在弹确认恢复本地 P 的文件")
        if target.read_text(encoding="utf-8") != "after\n":
            problems.append("空白 B 的 /undo 改动了本地 P 的文件")
        said = panel.undo_turn()
        if target.read_text(encoding="utf-8") != "after\n":
            problems.append(f"空白 B 直接 undo 仍恢复了本地 P 的快照：{said!r}")
        if "还没有可以撤回" not in said and "没有可撤回" not in said:
            problems.append(f"空白 B 的 undo 没有如实说不可用：{said!r}")
        assert not problems, "; ".join(problems)
    finally:
        cancel = getattr(panel, "_cancel_command_confirmation", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        _release(panel)


# ================================================================== P2-01
def test_p2_01_sidebar_visible_row_switches_p_b_p_and_retargets_composer(
        tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    from pet.chat.models import ChatMessage

    local = panel.current_session_id()
    panel.session.custom_title = "本地 P 标题"
    panel.session.messages = [ChatMessage("user", "本地P正文", message_id="p-msg-1")]
    assert panel.store.save(panel.session)
    panel.store.flush()
    client = _RecallClient()
    assistant = _SubmitCountingAssistant(client, config)
    assistant.workspace = str(workspace)
    lane._assistant = assistant
    lane._history_pager = None
    monkeypatch.setattr(lane, "owns_session",
                        lambda session_id, on_failure=None: str(session_id) == "session:B")
    monkeypatch.setattr(
        harness_sessions, "open_transcript",
        lambda _assistant, session_id, **_kwargs: harness_sessions.TranscriptPage(
            events=(), turns=(harness_sessions.TranscriptTurn(
                turn_id="turn:b1", user_text="线上B正文", assistant_text="线上B回答",
                terminal_state="completed"),),
            view=None, high_watermark=1, client=client,
            identity=assistant.identity(session_id), history_revision=(0, -1)))
    lane.session_metas = lambda: [harness_sessions.HarnessSessionMeta(
        session_id="session:B", title="线上 B 标题", updated_at="2026-12-15T00:00:00Z")]
    try:
        panel.refresh_sessions()
        row_b = panel._row_of_session("session:B")
        row_p = panel._row_of_session(local)
        assert row_b >= 0 and row_p >= 0
        panel.session_list.setCurrentRow(row_b)       # 真实侧栏点 B
        problems = []
        if panel.session_list.currentRow() != row_b:
            problems.append(
                f"B 可见时侧栏当前行不是 B：currentRow={panel.session_list.currentRow()} "
                f"B={row_b} P={row_p}")
        if panel.header_title() == "本地 P 标题":
            problems.append("B 可见时细头仍读取本地 P 的标题")
        texts = [bubble.text() for bubble in panel._bubbles]
        if not any("线上B正文" in text for text in texts):
            problems.append(f"B 正文没有上屏：{texts!r}")
        if panel._composer_owner().session_id != "session:B":
            problems.append(f"B 可见时编辑归属不是 B：{panel._composer_owner()!r}")

        panel.session_list.setCurrentRow(row_p)       # 再真实点回 P
        if panel.session_list.currentRow() != row_p:
            problems.append(
                f"点回 P 后侧栏当前行不是 P：{panel.session_list.currentRow()}")
        if panel.header_title() != "本地 P 标题":
            problems.append(f"点回 P 后细头标题不对：{panel.header_title()!r}")
        texts = [bubble.text() for bubble in panel._bubbles]
        if not any("本地P正文" in text for text in texts):
            problems.append(f"点回 P 后正文没有切回本地 P：{texts!r}")
        if any("线上B正文" in text for text in texts):
            problems.append(f"点回 P 后仍显示线上 B 正文：{texts!r}")
        expected_owner = session_mod.session_token(local)
        if panel._composer_owner().session_id != expected_owner:
            problems.append(
                "点回 P 后编辑归属/下次提交目标仍指向 B："
                f"{panel._composer_owner()!r} expected={expected_owner!r}")
        if lane.harness_session_id() != expected_owner:
            problems.append(
                f"点回 P 后 harness_session_id 仍是 B：{lane.harness_session_id()!r}")
        assert not problems, "; ".join(problems)
    finally:
        _release(panel)


# ================================================================== P2-02
def test_p2_02_leaving_turn_context_clears_memory_audit_and_checks_visible_owner(tmp_path):
    from pet.assistant.memory_turn_refs import TurnContext

    panel, lane, _config, _workspace = _make_panel(tmp_path)
    lane.session_metas = lambda: []
    try:
        first = panel.current_session_id()
        assert first and panel.store.save(panel.session)
        panel.new_session()
        second = panel.current_session_id()
        assert second and second != first and panel.store.save(panel.session)
        panel.store.flush()
        assert panel.select_session(first)

        online = lane.harness_session_id()
        lane._memory_turn = TurnContext.of(online, "turn:a-1")
        lane._memory_finished = (online, "turn:a-1")

        panel.new_session()                       # 新建：留在 A 的审计票据必须收掉
        problems = []
        noted = lane.turn_context()
        if noted.bound:
            problems.append(f"新建之后仍返回上一会话的回合：{noted!r}")
        if noted.finished:
            problems.append("新建之后仍把上一会话的完成标记挂在新对话上")
        if lane._memory_finished != ("", ""):
            problems.append(f"新建之后完成标记未清：{lane._memory_finished!r}")

        # 读取时复核可见 owner：即使把旧票据塞回来，当前可见会话不是 A 就不认。
        lane._memory_turn = TurnContext.of("session:not-visible", "turn:stale")
        lane._memory_finished = ("session:not-visible", "turn:stale")
        stale = lane.turn_context()
        if stale.bound or stale.finished:
            problems.append(f"读取时未复核可见 owner：{stale!r}")

        # 本地侧栏切换同样清掉上一会话的审计票据。
        assert panel.select_session(first)
        lane._memory_turn = TurnContext.of(lane.harness_session_id(), "turn:a-2")
        lane._memory_finished = (lane.harness_session_id(), "turn:a-2")
        assert panel.select_session(second)
        switched = lane.turn_context()
        if switched.bound or switched.finished or lane._memory_finished != ("", ""):
            problems.append(f"本地切换后仍保留旧轮审计：{switched!r} / {lane._memory_finished!r}")

        # 清空当前对话同样收掉。
        lane._memory_turn = TurnContext.of(lane.harness_session_id(), "turn:a-3")
        lane._memory_finished = (lane.harness_session_id(), "turn:a-3")
        try:
            lane.invalidate_history = lambda *_args, **_kwargs: True
            said = panel.clear_current_conversation()
        except Exception:  # noqa: BLE001 - 清空路径的其它副作用不属本用例，仍要求票据已清
            said = ""
        cleared = lane.turn_context()
        if cleared.bound or cleared.finished or lane._memory_finished != ("", ""):
            problems.append(f"清空对话后仍保留旧轮审计：{cleared!r} / said={said!r}")
        assert not problems, "; ".join(problems)
    finally:
        lane_async._release(panel)


# ================================================================== P1-03
class _HeartbeatDriver:
    """在慢 RPC 屏障期间用 Event/Condition 驱赶 GUI 定时器，不靠 sleep 赌时序。"""

    def __init__(self, panel, stages, *, min_ticks=3, safety=4.0):
        self.ticks: list = []
        self.blocked: list = []
        self._cond = threading.Condition()
        self._stages = list(stages)
        self._min_ticks = int(min_ticks)
        self._safety = float(safety)
        self._timer = QTimer(panel)
        self._timer.setInterval(4)
        self._timer.timeout.connect(self._tick)
        self._thread = threading.Thread(target=self._drive, name="test-heartbeat-driver",
                                        daemon=True)
        self._done = threading.Event()

    def _tick(self):
        with self._cond:
            self.ticks.append(1)
            self._cond.notify_all()

    def _drive(self):
        try:
            for entered, release in self._stages:
                if not entered.wait(self._safety):
                    self.blocked.append("gate-not-entered")
                    return
                with self._cond:
                    target = len(self.ticks) + self._min_ticks
                    ok = self._cond.wait_for(lambda: len(self.ticks) >= target,
                                             timeout=self._safety)
                if not ok:
                    self.blocked.append("gui-stalled")
                release.set()
        finally:
            self._done.set()

    def __enter__(self):
        self._timer.start()
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._timer.stop()
        self._thread.join(self._safety + 1)
        for _entered, release in self._stages:
            release.set()
        return False


class _StageRPC:
    """一次可阻塞的 RPC 屏障 + 线程记录。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list = []

    def run(self, name: str, value):
        from PySide6.QtCore import QThread

        self.calls.append({
            "name": name,
            "gui": QThread.currentThread() == app.thread(),
            "thread": threading.current_thread().name,
        })
        self.entered.set()
        assert self.release.wait(10), f"{name} 闸门没有被放行"
        return value


class _SlowSendTurn:
    def __init__(self, assistant, kwargs):
        self.assistant = assistant
        self.kwargs = dict(kwargs)
        self.text = ""
        self.identity = SessionIdentity(
            PROFILE, BACKEND, session_mod.session_token(kwargs["session_id"]),
            MAIN_BRANCH)
        self.client = assistant._client
        self.turn_id = kwargs["turn_id"]
        self.harness_turn_id = "turn:p1-03-slow"
        self.submission = None
        self.submitted = False
        self.started = False

    def submit(self):
        self.submitted = True
        self.assistant.submit_stage.run("session.submit", None)
        return SimpleNamespace(receipt={"turnId": self.harness_turn_id})

    def start(self):
        self.started = True
        return self

    def close(self):
        return None

    def cancel(self, **_kwargs):
        return SimpleNamespace(cancel_requested=True, quiescent=True)

    def pending_approvals(self):
        return ()


class _SlowSendAssistant:
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, workspace):
        self.workspace = str(workspace)
        self._client = SimpleNamespace(
            profile_id=PROFILE, backend_id=BACKEND, failure=None, connection_usable=True,
            subscribe=lambda _callback: (lambda: None))
        self.resolve_stage = _StageRPC()
        self.attach_stage = _StageRPC()
        self.submit_stage = _StageRPC()
        self.calls: list = []
        self.turns: list = []

    def client(self):
        return self._client

    def identity(self, session_id, *, branch_id=MAIN_BRANCH):
        return SessionIdentity(PROFILE, BACKEND, session_mod.session_token(session_id),
                               str(branch_id or MAIN_BRANCH))

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        self.resolve_stage.run("history.memorySources", None)
        self.attach_stage.run("session.attach", None)
        turn = _SlowSendTurn(self, kwargs)
        turn.text = str(text)
        self.turns.append(turn)
        return turn

    def close(self):
        return None


def test_p1_03_send_authority_attach_and_submit_run_off_gui_with_heartbeat(tmp_path):
    panel, lane, config, workspace = _make_panel(tmp_path)
    config.set("assistant_harness_verify", "off")
    assistant = _SlowSendAssistant(workspace)
    lane._assistant = assistant
    stages = [
        (assistant.resolve_stage.entered, assistant.resolve_stage.release),
        (assistant.attach_stage.entered, assistant.attach_stage.release),
        (assistant.submit_stage.entered, assistant.submit_stage.release),
    ]
    try:
        driver = _HeartbeatDriver(panel, stages)
        with driver:
            panel.set_input_text("慢 RPC 发送")
            panel.send_message()
        problems = []
        if driver.blocked:
            problems.append(f"慢 RPC 阻塞了 GUI 事件循环：{driver.blocked!r}")
        if len(driver.ticks) < 3:
            problems.append(f"慢 RPC 期间 GUI 定时器没有持续打点：{len(driver.ticks)}")
        rows = (assistant.resolve_stage.calls + assistant.attach_stage.calls
                + assistant.submit_stage.calls)
        if len(rows) != 3:
            problems.append(f"发送 RPC 阶段不完整：{rows!r}")
        on_gui = [row for row in rows if row["gui"]]
        if on_gui:
            problems.append(f"发送 RPC 仍在 GUI 线程执行：{on_gui!r}")
        if assistant.turns and not assistant.turns[-1].submitted:
            problems.append("提交没有走到 submit")
        assert not problems, "; ".join(problems)
    finally:
        lane.turn = None
        lane_async._release(panel)


def test_p1_03_history_first_open_runs_discover_and_transcript_off_gui_with_heartbeat(
        tmp_path, monkeypatch):
    panel, lane, config, workspace = _make_panel(tmp_path)
    client = _RecallClient()
    assistant = _RecallAssistant(client, config)
    assistant.workspace = str(workspace)
    lane._assistant = assistant
    lane._history_pager = None
    discover = _StageRPC()
    transcript = _StageRPC()
    def slow_discover(*_args, **_kwargs):
        return discover.run(
            "session.list",
            (harness_sessions.HarnessSessionMeta(session_id="session:B", title="线上 B"),))

    def slow_open(_assistant, session_id, **_kwargs):
        return transcript.run(
            "session.attach",
            harness_sessions.TranscriptPage(
                events=(), turns=(), view=None, high_watermark=0, client=client,
                identity=assistant.identity(session_id), history_revision=(0, -1)))

    monkeypatch.setattr(harness_sessions, "discover", slow_discover)
    monkeypatch.setattr(harness_sessions, "open_transcript", slow_open)
    stages = [
        (discover.entered, discover.release),
        (transcript.entered, transcript.release),
    ]
    try:
        driver = _HeartbeatDriver(panel, stages)
        with driver:
            opened = panel.select_session("session:B")
        problems = []
        if not opened:
            problems.append("历史首开没有完成")
        if driver.blocked:
            problems.append(f"历史首开阻塞了 GUI 事件循环：{driver.blocked!r}")
        if len(driver.ticks) < 3:
            problems.append(f"历史首开期间 GUI 定时器没有持续打点：{len(driver.ticks)}")
        rows = discover.calls + transcript.calls
        on_gui = [row for row in rows if row["gui"]]
        if on_gui:
            problems.append(f"历史首开 RPC 仍在 GUI 线程执行：{on_gui!r}")
        if len(discover.calls) != 1 or len(transcript.calls) != 1:
            problems.append(f"历史首开 RPC 次数不对：{rows!r}")
        assert not problems, "; ".join(problems)
    finally:
        lane_async._release(panel)


class _GoalContinueTurn:
    def __init__(self, assistant, kwargs, text):
        self.assistant = assistant
        self.kwargs = dict(kwargs)
        self.text = str(text)
        self.client = assistant._client
        self.identity = assistant.identity(kwargs["session_id"])
        self.turn_id = kwargs["turn_id"]
        self.harness_turn_id = "turn:p1-03-goal"
        self.submission = None
        self.started = False
        self.submitted = False

    def submit(self):
        self.submitted = True
        return SimpleNamespace(receipt={"turnId": self.harness_turn_id})

    def start(self):
        self.started = True
        return self

    def close(self):
        return None

    def cancel(self, **_kwargs):
        return SimpleNamespace(cancel_requested=True, quiescent=True)

    def pending_approvals(self):
        return ()


class _GoalContinueAssistant:
    profile_id = PROFILE
    backend_id = BACKEND

    def __init__(self, client, workspace):
        self._client = client
        self.workspace = str(workspace)
        self.turns: list = []

    def client(self):
        return self._client

    def identity(self, session_id, *, branch_id=MAIN_BRANCH):
        return SessionIdentity(PROFILE, BACKEND, session_mod.session_token(session_id),
                               str(branch_id or MAIN_BRANCH))

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        turn = _GoalContinueTurn(self, kwargs, text)
        self.turns.append(turn)
        return turn

    def close(self):
        return None


class _SlowGoalClient:
    profile_id = PROFILE
    backend_id = BACKEND
    instance_id = "instance:goal-slow"
    instance_epoch = 1
    failure = None
    connection_usable = True

    def __init__(self):
        self.resume_stage = _StageRPC()
        self.calls: list = []
        self.goal = {
            "goalId": "goal:p1-03-slow",
            "objective": "慢 RPC 继续目标",
            "status": "paused",
            "storedRevision": 2,
            "nextAction": "user_paused",
            "acceptance": {"mode": "all", "criteria": []},
            "uncovered": [],
            "evidence": [],
        }

    def call(self, method, params, *, timeout=None):
        from PySide6.QtCore import QThread
        from copy import deepcopy

        self.calls.append({
            "name": method,
            "gui": QThread.currentThread() == app.thread(),
            "thread": threading.current_thread().name,
        })
        if method == "goal.resume":
            assert params["expectedRevision"] == self.goal["storedRevision"]
            self.resume_stage.run("goal.resume", None)
            self.goal["status"] = "active"
            self.goal["storedRevision"] += 1
            return {"accepted": True}
        if method == "goal.list":
            return {"goals": [deepcopy(self.goal)]}
        raise AssertionError(f"unexpected goal method {method}")


class _GoalConnection:
    def __init__(self, client, store_root):
        self._client = client
        self.store_root = str(store_root)

    def client(self):
        return self._client

    def call(self, method, params=None):
        return self._client.call(method, dict(params or {}))


def test_p1_03_goal_continue_runs_resume_rpc_off_gui_with_heartbeat(tmp_path):
    from PySide6.QtWidgets import QPushButton
    from pet.assistant import goal_continue
    from pet.assistant.goal_conversation_card import GoalConversationCard

    panel, lane, config, workspace = _make_panel(tmp_path)
    client = _SlowGoalClient()
    assistant = _GoalContinueAssistant(client, workspace)
    lane._assistant = assistant
    lane.session_metas = lambda: []
    connection = _GoalConnection(client, tmp_path / "missing-store")
    identity = {
        "profileId": PROFILE, "backendId": BACKEND,
        "sessionId": session_mod.session_token(panel.current_session_id()),
        "branchId": MAIN_BRANCH, "instanceId": "instance:goal-slow",
        "instanceEpoch": 1,
    }

    def submit_continuation(link, goal):
        return goal_continue.submit(panel, link, goal)

    card = GoalConversationCard(
        lambda: connection, lambda _link: (lambda: dict(identity)),
        submit_continuation=submit_continuation)
    try:
        card.show()
        card.refresh()
        assert wait_for_qt(lambda: bool(card._rows) and not card._loading, 5), (
            "目标卡没有完成首次加载")
        buttons = [button for button in card.findChildren(QPushButton)
                   if button.text() == "继续" and button.isVisible()]
        assert buttons, "目标卡上没有可见的「继续」按钮"
        stages = [(client.resume_stage.entered, client.resume_stage.release)]
        driver = _HeartbeatDriver(panel, stages)
        with driver:
            buttons[0].click()
        problems = []
        if driver.blocked:
            problems.append(f"目标继续阻塞了 GUI 事件循环：{driver.blocked!r}")
        if len(driver.ticks) < 3:
            problems.append(f"目标继续期间 GUI 定时器没有持续打点：{len(driver.ticks)}")
        rows = client.resume_stage.calls
        if not rows:
            problems.append("goal.resume 没有被调用")
        on_gui = [row for row in rows if row["gui"]]
        if on_gui:
            problems.append(f"goal.resume 仍在 GUI 线程执行：{on_gui!r}")
        bad_list = [row for row in client.calls
                    if row["name"] == "goal.list" and row["gui"]]
        if bad_list:
            problems.append(f"目标继续后的 goal.list 仍在 GUI 线程：{bad_list!r}")
        if client.goal["status"] != "active":
            problems.append(f"目标没有被恢复成 active：{client.goal!r}")
        if not assistant.turns:
            problems.append("目标继续没有真的提交续作回合")
        assert not problems, "; ".join(problems)
    finally:
        card.close()
        lane.turn = None
        lane_async._release(panel)


class _SlowUndoClient(_RecallClient):
    def __init__(self):
        super().__init__()
        self.read_stage = _StageRPC()

    def read_rewind(self, identity, turn_id):
        self.read_stage.run("rewind.read", None)
        return {
            "kind": "rewindRead", "owner": "rust", "turnId": turn_id,
            "availability": "ready", "revision": "sha256:revision",
            "entries": [{
                "target": {"normalized": "a.txt"},
                "after": {"state": "file", "digest": "sha256:a"},
            }],
        }


def test_p1_03_undo_precheck_runs_rewind_read_off_gui_with_heartbeat(tmp_path):
    panel, lane, config, workspace = _make_panel(tmp_path)
    client = _SlowUndoClient()
    assistant = _RecallAssistant(client, config)
    assistant.profile_id = PROFILE
    assistant.backend_id = BACKEND
    assistant.workspace = str(workspace)
    lane._assistant = assistant
    lane._history_pager = None
    lane.rewind_turn = "turn:undo-slow"
    lane._rewind_session = lane.harness_session_id()
    stage = client.read_stage
    try:
        driver = _HeartbeatDriver(panel, [(stage.entered, stage.release)])
        with driver:
            panel.set_input_text("/undo")
            panel.send_message()
        problems = []
        if driver.blocked:
            problems.append(f"undo 预检阻塞了 GUI 事件循环：{driver.blocked!r}")
        if len(driver.ticks) < 3:
            problems.append(f"undo 预检期间 GUI 定时器没有持续打点：{len(driver.ticks)}")
        if not stage.calls:
            problems.append("rewind.read 预检没有被调用")
        on_gui = [row for row in stage.calls if row["gui"]]
        if on_gui:
            problems.append(f"rewind.read 预检仍在 GUI 线程执行：{on_gui!r}")
        assert not problems, "; ".join(problems)
    finally:
        cancel = getattr(panel, "_cancel_command_confirmation", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        lane_async._release(panel)
