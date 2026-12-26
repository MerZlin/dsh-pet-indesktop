# -*- coding: utf-8 -*-
"""DS FINAL2 F-01/F-02/F-03/F-04 修前回归（真实面板 / 真实 HarnessLane / 真实 SessionIdentity）。

覆盖 `REVIEW-RELEASE-FINAL2-DS-20261214.md` 的四项身份/提问接线缺陷：

* F-01：真实 Harness 回合同时带产品 `turn_id`（uuid）与线上 `harness_turn_id`（`turn:…`）
  时，撤回登记与运行中标记必须使用线上 turn，而不是产品标签；
* F-02：活跃 Harness 回合里的子任务 cancel / resume / read / list 必须携带线上
  `turn:…`（namespaced 校验通过、真的发出 RPC、不误报父回合结束）；
* F-03：运行中撤回成功 fork 后，原文草稿必须写到新分支，DraftStore 缓存按分支匹配，
  切走与关窗重开不丢；
* F-04：Harness 有待答提问卡时，输入框 Enter / Ctrl+Enter 应走 `question.respond`，
  既不入排队也不当 steering；旧 ask 与普通发送保持既有路由。

不连真实 provider、不启动真实 pet-harness 子进程、不跑全量 pytest / Cargo / commit。
所有模型/传输均为进程内可控替身；回合替身同时具备两个不同值的回合字段。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import draft_store  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import recall_action  # noqa: E402
from pet.assistant import task_resume as task_resume_mod  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.chat import question_card as question_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import QuestionResult, SessionIdentity  # noqa: E402
from pet.harness_client.client import RecallReport, question_from_notification  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_assistant_subtask_controls import (  # noqa: E402
    _client as _wire_client,
    _task_cancel_answer,
    _task_read_answer,
)

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _block_real_harness_binary(monkeypatch, tmp_path):
    """面板构造期的 session.list 发现不得拉起真实 pet-harness 子进程。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))


PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = "branch:main"
FORK_BRANCH = "branch:final2-fork"
PRODUCT_TURN = "191ead05231641b081f9a1ffe66c3601"
WIRE_TURN = "turn:final2-wire"
ANCHOR = "event:final2-anchor"
TEXT = "把这句话撤回再改"
TASK = "task:7-0001"

QUESTION_ID = "question:final2"
ANSWER = "好，继续"


# ------------------------------------------------------------------ 公共替身
def _intent_event(turn_id: str = WIRE_TURN, text: str = TEXT) -> SimpleNamespace:
    return SimpleNamespace(
        category="user_intent",
        identity=SimpleNamespace(turn_id=turn_id),
        envelope={"eventId": ANCHOR},
        payload={"preview": text, "intentKind": "user_message"},
    )


class _FakeClient:
    """可控传输/投影替身：不建连接，不访问网络。"""

    instance_id = "instance:final2"
    instance_epoch = 1
    failure = None

    def __init__(self) -> None:
        self.events: list = []
        self.attach_calls: list = []
        self.recall_calls: list = []
        self.question_answers: list = []
        self.list_calls: list = []

    def subscribe(self, callback):
        return lambda: None

    def projection(self, identity):
        return SimpleNamespace(events=tuple(self.events), history_revision=(0, -1))

    def recall(self, identity, *, anchor_event_id: str, turn_id: str = ""):
        self.recall_calls.append((identity, anchor_event_id, turn_id))
        return RecallReport(
            status="forked",
            turn_id=turn_id,
            cancel_requested=True,
            execution_quiescent=True,
            waited_ms=1,
            branch_id=FORK_BRANCH,
            parent_branch_id=identity.branch_id,
            from_turn_id=turn_id,
            anchor={"eventId": anchor_event_id, "contentDigest": ""},
        )

    def read_rewind(self, identity, turn_id: str):
        return {"entries": []}

    def read_blob_text(self, digest: str) -> str:
        return TEXT

    def attach(self, identity, **kwargs):
        self.attach_calls.append(identity)
        return SimpleNamespace(subscription_id="subscription:fake")

    def list_all_sessions(self, **kwargs):
        self.list_calls.append(dict(kwargs))
        return []

    def call(self, method, params):
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def respond_question(self, params, answer=None):
        assert answer is None, "lane 应传 QuestionPrompt.respond_params 的 Mapping"
        data = dict(params or {})
        entry = {
            "questionId": data.get("questionId"),
            "questionRevision": data.get("questionRevision"),
            "answer": data.get("answer"),
            "identity": dict(data.get("identity") or {}),
        }
        self.question_answers.append(entry)
        return QuestionResult(
            question_id=str(entry["questionId"] or ""),
            question_revision=int(entry["questionRevision"] or 0),
            resolved=True,
            late=False,
            answered_at="2026-12-14T00:00:00Z",
        )


class _DualFieldTurn:
    """与真实 `HarnessTurn` 同形：产品 `turn_id`(uuid) 与线上 `harness_turn_id` 同时存在且不同。"""

    def __init__(self, identity: SessionIdentity, client, *, turn_id: str = PRODUCT_TURN,
                 harness_turn_id: str = WIRE_TURN, text: str = "", kwargs: dict | None = None):
        self.identity = identity
        self.client = client
        self.turn_id = str(turn_id)
        self.harness_turn_id = str(harness_turn_id)
        self.text = str(text)
        self.kwargs = dict(kwargs or {})
        self.context = self.kwargs.get("context")
        self.submission = None
        self.submitted = False
        self.started = False
        self.cancelled = False
        self.closed = False
        self.steer_calls: list = []

    def submit(self):
        self.submitted = True
        return SimpleNamespace(receipt=None)

    def start(self):
        self.started = True

    def cancel(self, **_kwargs):
        self.cancelled = True
        return SimpleNamespace(cancel_requested=True, quiescent=True)

    def close(self):
        self.closed = True

    def steer(self, text, **_kwargs):
        self.steer_calls.append(str(text))
        return SimpleNamespace(receipt=None)

    def pending_approvals(self):
        return ()


class _FakeAssistant:
    """与真实 `HarnessAssistant` 同名面；身份一律使用真实 `SessionIdentity`。"""

    backend_id = BACKEND

    def __init__(self, workspace, client=None) -> None:
        self.workspace = str(workspace)
        self.turns: list = []
        self._client = client if client is not None else _FakeClient()

    @property
    def engine(self):
        return "stdio"

    def client(self):
        return self._client

    def identity(self, session_id, branch_id: str = "") -> SessionIdentity:
        return SessionIdentity(
            profile_id=PROFILE,
            backend_id=BACKEND,
            session_id=session_mod.session_token(session_id),
            branch_id=str(branch_id or MAIN_BRANCH),
        )

    def available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    def submit_refusal(self) -> str:
        return ""

    def submit_turn(self, text, **kwargs):
        turn = _DualFieldTurn(
            self.identity(kwargs["session_id"]),
            self._client,
            turn_id=kwargs["turn_id"],
            harness_turn_id=WIRE_TURN,
            text=text,
            kwargs=kwargs,
        )
        self.turns.append(turn)
        return turn

    def close(self) -> None:
        return None

    def detach_all(self) -> int:
        return 0


def _make_panel(tmp_path, *, client=None):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    config.set("assistant_harness_verify", "off")
    assert config.save() is True
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    lane = lane_mod.HarnessLane(panel)
    assistant = _FakeAssistant(workspace, client=client)
    lane._assistant = assistant
    panel._harness_lane = lane
    return panel, lane, assistant, config, workspace


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _store_for(config, owner: ComposerOwner) -> draft_store.DraftStore:
    return draft_store.DraftStore(
        config,
        owner.draft_key,
        owner_session_id=owner.session_id,
        branch_id=owner.branch_id,
    )


# ================================================================== F-01
def test_f01_dual_field_turn_recall_and_running_mark_use_wire_turn(tmp_path):
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path)
    try:
        assistant.client().events = [_intent_event()]
        panel.set_input_text(TEXT)
        panel.send_message()

        turn = lane.turn
        assert turn is not None, f"这一轮没有提交：{panel.state_text()}"
        assert turn.turn_id and turn.harness_turn_id
        assert turn.turn_id != turn.harness_turn_id, (
            "替身必须同时具备两个不同值的真实 HarnessTurn 回合字段")

        bubble = next(b for b in panel._bubbles if b.role == "user" and b.text() == TEXT)
        assert lane.recall_turn_record(bubble) == (
            turn.identity.session_id, MAIN_BRANCH, WIRE_TURN)
        assert lane.recall_turn_id() == WIRE_TURN, (
            f"运行中 recall_turn_id 用了产品标签 {lane.recall_turn_id()!r}，不是线上 {WIRE_TURN!r}")

        target = recall_action.target(panel, bubble)
        assert target.ok(), target.reason
        assert target.turn_id == WIRE_TURN
        assert target.anchor_event_id == ANCHOR
        assert bubble.recall_action.mode() == recall_action.MODE_RUNNING, (
            f"运行中气泡应显示「停止并编辑」，实际 mode={bubble.recall_action.mode()!r} "
            f"reason={bubble.recall_action.hidden_reason()!r}")
    finally:
        _release(panel)


@pytest.mark.parametrize('head', [MAIN_BRANCH, FORK_BRANCH])
def test_c09_hover_local_and_click_rechecks_head(tmp_path, head):
    calls = []
    projections = []

    class Client(_FakeClient):
        def call(self, method, params):
            if method == 'history.memorySources':
                calls.append(method)
                return {'kind': 'historyMemorySources', 'authority': {'currentBranchId': head}}
            return super().call(method, params)

        def projection(self, identity):
            projections.append(identity)
            return super().projection(identity)

    client = Client()
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path, client=client)
    try:
        client.events = [_intent_event()]
        panel.set_input_text(TEXT)
        panel.send_message()
        online = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
        online.config, online.profile_id, online.backend_id = config, PROFILE, BACKEND
        online._client = client
        assistant.identity = online.identity
        bubble = next(b for b in panel._bubbles if b.role == 'user')
        bubble.set_hovered(True)
        calls.clear()
        projections.clear()
        for _ in range(3):
            bubble.recall_action.sync()
        assert not calls, len(calls)
        assert projections == [lane.turn.identity] * 3
        assert not bubble.recall_action.button.isHidden()
        outcome = recall_action.perform(bubble)
        assert calls == ['history.memorySources']
        assert outcome.ok == (head == MAIN_BRANCH)
        assert len(client.recall_calls) == int(head == MAIN_BRANCH)
    finally:
        _release(panel)


def test_f01_without_wire_turn_id_recall_is_unavailable_not_product_uuid(tmp_path):
    panel, lane, assistant, _config, _workspace = _make_panel(tmp_path)
    try:
        assistant.client().events = []
        identity = SessionIdentity(
            PROFILE, BACKEND, session_mod.session_token(panel.current_session_id()), MAIN_BRANCH)
        turn = _DualFieldTurn(
            identity, assistant.client(), turn_id=PRODUCT_TURN, harness_turn_id="")
        lane.turn = turn
        bubble = panel._add_bubble("user", TEXT)

        assert lane.recall_turn_id() == "", "回执未到线上 turnId 时撤回身份应不可用"
        lane._remember_turn_bubble(bubble, turn)
        assert lane.recall_turn_record(bubble) == (), "不得拿产品 uuid 充当线上登记"
        target = recall_action.target(panel, bubble)
        assert not target.ok()
        assert target.turn_id != PRODUCT_TURN
    finally:
        _release(panel)


# ================================================================== F-02
def _wire_lane(tmp_path, answer):
    real_client, transport = _wire_client(answer)
    panel, lane, _assistant, _config, _workspace = _make_panel(
        tmp_path, client=real_client)
    identity = SessionIdentity(
        PROFILE, BACKEND,
        session_mod.session_token(panel.current_session_id()),
        MAIN_BRANCH,
    )
    turn = _DualFieldTurn(identity, real_client)
    lane.turn = turn
    return panel, lane, turn, transport, real_client, identity


def test_f02_cancel_child_uses_wire_turn_and_emits_rpc(tmp_path):
    def answer(frame):
        assert frame["method"] == "task.cancel", frame
        return _task_cancel_answer(parentTurnId=WIRE_TURN)

    panel, lane, turn, transport, real_client, _identity = _wire_lane(tmp_path, answer)
    try:
        assert turn.turn_id != turn.harness_turn_id
        outcome = lane._on_child_cancel(TASK)

        sent = transport.sent()
        assert sent["method"] == "task.cancel"
        assert sent["params"]["taskId"] == TASK
        assert sent["params"]["identity"]["turnId"] == WIRE_TURN, (
            f"task.cancel 必须带线上父回合，实际 {sent['params']['identity'].get('turnId')!r}")
        assert outcome.accepted and outcome.settled, outcome.note
    finally:
        _release(panel)
        real_client.close()


def test_f02_resume_verdict_and_rpc_use_wire_turn(tmp_path):
    def answer(frame):
        assert frame["method"] == "task.resume", frame
        return {
            "kind": "taskResume",
            "taskId": TASK,
            "parentTurnId": WIRE_TURN,
            "childSessionId": "session:child-1",
            "status": "running",
            "queued": False,
        }

    panel, lane, turn, transport, real_client, identity = _wire_lane(tmp_path, answer)
    try:
        lane._child_parents[TASK] = (identity, WIRE_TURN)
        row = SimpleNamespace(task_id=TASK, status="committed", has_role=False)
        verdict = lane._resume_verdict(row)
        assert verdict.allowed is True, (
            f"父回合仍在运行，续跑不应被误判：{verdict.reason!r}")

        outcome = lane._on_child_resume(TASK)
        sent = transport.sent()
        assert sent["method"] == "task.resume"
        assert sent["params"]["taskId"] == TASK
        assert sent["params"]["identity"]["turnId"] == WIRE_TURN
        assert sent["params"]["prompt"] == task_resume_mod.DEFAULT_PROMPT
        assert outcome.accepted and outcome.running, outcome.note
    finally:
        _release(panel)
        real_client.close()


def test_f02_child_read_without_parent_map_uses_wire_turn(tmp_path):
    def answer(frame):
        assert frame["method"] == "task.read", frame
        return _task_read_answer(parentTurnId=WIRE_TURN)

    panel, lane, turn, transport, real_client, _identity = _wire_lane(tmp_path, answer)
    try:
        lane._child_parents.clear()
        view = lane._read_child_task(TASK)
        sent = transport.sent()
        assert sent["method"] == "task.read"
        assert sent["params"]["taskId"] == TASK
        assert sent["params"]["identity"]["turnId"] == WIRE_TURN
        assert view.parent_turn_id == WIRE_TURN
        assert view.tool_calls and view.tool_calls[0].tool == "fs.read"
    finally:
        _release(panel)
        real_client.close()


def test_f02_task_list_fallback_without_view_turn_uses_wire_turn(tmp_path):
    spawn_row = {
        "tool_name": "task.spawn",
        "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                    "600000 ms wall clock, 300000 ms tool time)"),
        "outcome": "succeeded",
        "operation_id": "op-spawn",
        "turn_id": WIRE_TURN,
    }

    def answer(frame):
        assert frame["method"] == "task.list", frame
        return {
            "kind": "taskList",
            "parentTurnId": WIRE_TURN,
            "maxChildren": 2,
            "workRequestLimit": 4,
            "poolRequestLimit": 5,
            "children": [],
        }

    panel, lane, turn, transport, real_client, _identity = _wire_lane(tmp_path, answer)
    try:
        view = SimpleNamespace(
            tools=(spawn_row,),
            turn_id="",
            session_id=lane.harness_session_id(),
            branch_id=MAIN_BRANCH,
            is_terminal=False,
        )
        lane._sync_task_tree(view)
        assert wait_for_qt(lambda: not lane._task_read_busy, budget=5.0)

        sent = transport.sent()
        assert sent["method"] == "task.list"
        assert sent["params"]["identity"]["turnId"] == WIRE_TURN
        assert WIRE_TURN in lane._task_lists
    finally:
        _release(panel)
        real_client.close()


def test_f02_without_wire_turn_id_child_calls_are_unavailable_not_product_uuid(tmp_path):
    panel, lane, assistant, _config, _workspace = _make_panel(tmp_path)
    calls: list = []

    class _ProbeClient:
        instance_id = "instance:probe"
        instance_epoch = 1
        failure = None

        def subscribe(self, callback):
            return lambda: None

        def projection(self, identity):
            return SimpleNamespace(events=(), history_revision=(0, -1))

        def cancel_child(self, identity, task_id, *, turn_id="", **_kwargs):
            calls.append(("task.cancel", task_id, turn_id))
            return SimpleNamespace(
                task_id=task_id, accepted=True, reason="", phase="", phase_before="",
                settled=True, drained=True, quiescent=True, processes_still_running=(),
                note="")

        def read_child(self, identity, task_id, *, turn_id=""):
            calls.append(("task.read", task_id, turn_id))
            return SimpleNamespace(tool_calls=(), tool_calls_known=True,
                                   tool_time_spent_ms=0, parent_turn_id=turn_id)

        def resume_child(self, identity, task_id, *, prompt="", turn_id=""):
            calls.append(("task.resume", task_id, turn_id))
            return SimpleNamespace(task_id=task_id, status="running", queued=False,
                                   child_session_id="session:child")

        def list_tasks(self, identity, *, turn_id=""):
            calls.append(("task.list", "", turn_id))
            return SimpleNamespace(children=())

    probe = _ProbeClient()
    assistant._client = probe
    identity = SessionIdentity(
        PROFILE, BACKEND, session_mod.session_token(panel.current_session_id()), MAIN_BRANCH)
    turn = _DualFieldTurn(
        identity, probe, turn_id=PRODUCT_TURN, harness_turn_id="")
    lane.turn = turn
    try:
        assert lane._child_task_identity() == (None, "")
        cancel = lane._on_child_cancel(TASK)
        assert cancel.refused
        with pytest.raises(RuntimeError):
            lane._read_child_task(TASK)
        resume = lane._on_child_resume(TASK)
        assert not resume.accepted
        view = SimpleNamespace(
            tools=({
                "tool_name": "task.spawn",
                "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                            "600000 ms wall clock, 300000 ms tool time)"),
                "outcome": "succeeded",
                "operation_id": "op-spawn",
                "turn_id": WIRE_TURN,
            },),
            turn_id="",
            session_id=lane.harness_session_id(),
            branch_id=MAIN_BRANCH,
            is_terminal=False,
        )
        lane._sync_task_tree(view)
        assert wait_for_qt(lambda: not lane._task_read_busy, budget=5.0)
        assert calls == [], f"回执未到线上 turnId 时不得发出任何子任务 RPC：{calls!r}"
    finally:
        _release(panel)


# ================================================================== F-03
def _recall_fixture(tmp_path):
    panel, lane, assistant, config, workspace = _make_panel(tmp_path)
    client = assistant.client()
    client.events = [_intent_event()]
    product_session = panel.current_session_id()
    identity = SessionIdentity(
        PROFILE, BACKEND,
        session_mod.session_token(product_session),
        MAIN_BRANCH,
    )
    turn = _DualFieldTurn(identity, client)
    lane.turn = turn
    return panel, lane, assistant, config, workspace, turn


def test_f03_recall_writes_draft_to_forked_branch_while_turn_stays_old_branch(tmp_path):
    panel, lane, assistant, config, _workspace, turn = _recall_fixture(tmp_path)
    try:
        assert lane.turn is turn and turn.identity.branch_id == MAIN_BRANCH
        online_session = lane.harness_session_id()
        forked = ComposerOwner(online_session, FORK_BRANCH)
        old = ComposerOwner(online_session, MAIN_BRANCH)
        old_store = _store_for(config, old)
        assert old_store.write("旧分支已有草稿").saved
        assert panel._draft_store().branch_id == MAIN_BRANCH, "先缓存旧分支 store"

        outcome = message_recall.recall_message(
            panel, turn_id=WIRE_TURN, anchor_event_id=ANCHOR)
        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert outcome.branch_id == FORK_BRANCH
        assert outcome.text == TEXT
        assert panel.input_text() == TEXT
        assert lane.composer_owner().branch_id == FORK_BRANCH, (
            "旧 turn 对象不得让 _selected_branch 覆盖新 fork")
        assert panel._composer_owner().branch_id == FORK_BRANCH
        assert panel._draft_store().branch_id == FORK_BRANCH, "缓存必须切到新分支"

        forked_read = _store_for(config, forked).read()
        assert forked_read.state == draft_store.READ_OK and forked_read.draft is not None, (
            "撤回原文必须写到新分支草稿")
        assert forked_read.draft.text == TEXT
        old_read = old_store.read()
        assert old_read.state == draft_store.READ_OK and old_read.draft.text == "旧分支已有草稿", (
            "旧分支已有不同草稿不许被撤回清掉或覆盖")
    finally:
        _release(panel)


def test_f03_recall_attachment_is_written_to_forked_draft(tmp_path):
    from pet.assistant import attachment_ref, attachment_store

    panel, lane, assistant, config, _workspace, turn = _recall_fixture(tmp_path)
    try:
        doc = tmp_path / "撤回附件.txt"
        doc.write_text("附件正文", encoding="utf-8")
        online_session = lane.harness_session_id()
        old = ComposerOwner(online_session, MAIN_BRANCH)
        old_store = _store_for(config, old)
        assert old_store.write("旧分支草稿").saved
        ledger = attachment_store.AttachmentLedger(config, online_session)
        recorded = ledger.record(
            turn_id=PRODUCT_TURN, text=TEXT, display_text=TEXT, paths=[doc])
        assert recorded.accepted, recorded.reason
        anchor = (PROFILE, BACKEND, online_session, MAIN_BRANCH, WIRE_TURN)
        assert ledger.bind_harness(PRODUCT_TURN, anchor)
        assert ledger.lookup_harness(anchor)[0].turn_id == PRODUCT_TURN

        outcome = message_recall.recall_message(
            panel, turn_id=WIRE_TURN, anchor_event_id=ANCHOR)
        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert [Path(path).name for path in outcome.attachments] == [doc.name]
        assert [Path(path).name for path in panel.attachment_paths] == [doc.name]
        assert panel._composer_owner().branch_id == FORK_BRANCH

        forked = ComposerOwner(online_session, FORK_BRANCH)
        draft = _store_for(config, forked).read()
        assert draft.state == draft_store.READ_OK and draft.draft is not None
        assert draft.draft.text == TEXT
        assert len(draft.draft.refs) == 1
        resolved = attachment_ref.resolve(draft.draft.refs[0])
        assert resolved.ok and Path(resolved.path) == doc
        assert old_store.read().draft.text == "旧分支草稿"
    finally:
        _release(panel)


@pytest.mark.parametrize('size, original', [(1, ' hello '), (900, ' hello '), (900, '')])
def test_c05_attachment_recall_uses_original_words(tmp_path, size, original):
    from pet.assistant.harness_context import digest_of

    class Client(_FakeClient):
        def recall(self, identity, **kwargs):
            from dataclasses import replace

            return replace(super().recall(identity, **kwargs), anchor={
                'eventId': ANCHOR, 'contentDigest': digest_of(request)})

        def read_blob_text(self, digest):
            reads.append(digest)
            return {digest_of(request): request, digest_of(original): original}[digest]

    reads = []
    client = Client()
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path, client=client)
    try:
        doc = tmp_path / 'a.txt'
        doc.write_text('x' * size, encoding='utf-8')
        assert panel.attachments.add_attachments([doc]) == [doc]
        panel.set_input_text(original)
        panel.send_message()
        turn = lane.turn
        assert turn is not None, panel.state_text()
        request = turn.context.user
        assert doc.name in request and request != original
        event = _intent_event()
        event.payload = {'intentKind': 'user_message', 'contentRef': {'digest': digest_of(request)}}
        if size == 1:
            assert len(request.encode()) <= 512
            event.payload['contentRef']['preview'] = request[:200]
        else:
            assert len(request.encode()) > 512
        if original:
            assert turn.context.structured['originalUserText']['text'] == original
            event.payload.update(userTextVersion=1, userTextRef={
                'digest': digest_of(original), 'preview': original})
        client.events = [event]
        bubble = next(b for b in panel._bubbles if b.role == 'user')
        outcome = recall_action.perform(bubble)
        assert outcome.ok, outcome.reason
        assert panel.input_text() == outcome.text == original
        assert reads == ([digest_of(original)] if original else [])
        assert list(panel.attachment_paths) == [doc]
        draft = _store_for(config, lane.composer_owner()).read().draft
        assert draft.text == original and len(draft.refs) == 1
    finally:
        _release(panel)


def test_c05_history_binding_keeps_original_ref_outside_projection(tmp_path):
    client = _FakeClient()
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path, client=client)
    try:
        event = _intent_event()
        event.payload = {'userTextVersion': 1, 'userTextRef': {'digest': 'original'},
                         'contentRef': {'digest': 'request', 'preview': '宿主上下文'}}
        identity = assistant.identity(lane.harness_session_id())
        history = recall_action.history_context(identity, [event])
        bubble = panel._add_bubble('user', TEXT)
        history.bind(bubble, SimpleNamespace(turn_id=WIRE_TURN, user_text=TEXT))
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED
        reads = []
        client.read_blob_text = lambda digest: reads.append(digest) or TEXT
        assert recall_action.perform(bubble).text == TEXT
        assert reads == ['original']
    finally:
        _release(panel)


def test_f03_draft_store_cache_matches_branch_change(tmp_path):
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path)
    try:
        main_store = panel._draft_store()
        assert main_store is not None and main_store.branch_id == MAIN_BRANCH

        assert message_recall.remember_branch(
            config, lane.harness_session_id(), FORK_BRANCH)
        store = panel._draft_store()
        assert store is not None
        assert store.branch_id == FORK_BRANCH, (
            f"DraftStore 缓存复用了旧分支 {store.branch_id!r}，没有按 branch 重建")

        panel.set_input_text(TEXT)
        assert panel._stash_draft()
        online_session = lane.harness_session_id()
        forked = _store_for(config, ComposerOwner(online_session, FORK_BRANCH)).read()
        old = _store_for(config, ComposerOwner(online_session, MAIN_BRANCH)).read()
        assert forked.state == draft_store.READ_OK and forked.draft.text == TEXT
        assert old.state == draft_store.READ_MISSING
    finally:
        _release(panel)


def test_f03_recalled_draft_survives_switch_and_close_reopen(tmp_path):
    from dataclasses import replace

    from pet.assistant.harness_projection import PHASE_TERMINAL, Projection

    panel, lane, assistant, config, _workspace = _make_panel(tmp_path)
    reopened = None
    try:
        assistant.client().events = [_intent_event()]
        panel.set_input_text(TEXT)
        panel.send_message()
        turn = lane.turn
        assert turn and panel._busy and panel._active_request_id == turn.turn_id
        bubble = next(b for b in panel._bubbles if b.role == 'user')
        cancelled = Projection(
            session_id=turn.identity.session_id, branch_id=MAIN_BRANCH,
            turn_id=WIRE_TURN, terminal_turn_id=WIRE_TURN, phase=PHASE_TERMINAL,
            terminal_state='cancelled', body='迟到的 main 正文', summary='旧分支结论')
        hop = lane._hop_instance()
        outcome = recall_action.perform(bubble)
        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert lane.turn is turn and panel._busy
        assert lane.composer_owner().branch_id == FORK_BRANCH
        # 撤回不再阻塞 GUI（网络/读取在 worker），所以「旧分支的迟到终态」是撤回**之后**
        # 才到的——这才是它的真实时序。排入队列，由下面的 processEvents 交付；交付时新分支
        # 已登记，它只会收口原轮、绝不把旧正文/结论写进新分支。
        hop.changed.emit(cancelled)
        hop.finished.emit(cancelled)
        for foreign in (replace(cancelled, session_id='session:other'),
                        replace(cancelled, branch_id='branch:other'),
                        replace(cancelled, terminal_turn_id='turn:other')):
            lane.on_terminal(foreign)
            assert lane.turn is turn and panel._active_request_id == turn.turn_id and panel._busy
        app.processEvents()
        assert not panel._busy and panel._active_request_id is None and lane.turn is None
        assert panel._turn_job is None and lane.last_view is not cancelled
        assert panel.input_text() == TEXT and lane.composer_owner().branch_id == FORK_BRANCH
        assert all(cancelled.body not in b.text() for b in panel._bubbles)
        assert cancelled.summary not in panel.state_text()
        assert panel.store.save(panel.session)
        panel.store.flush()
        first = panel.current_session_id()

        panel.new_session()
        _pump_deferred()
        assert panel.current_session_id() != first
        assert panel.select_session(first)
        assert panel.input_text() == TEXT, (
            "切走再切回该会话，新分支草稿必须还在")

        panel.done(0)
        _pump_deferred()

        reopened = asst_panel.AssistantPanel(config, service=_FakeService())
        lane2 = lane_mod.HarnessLane(reopened)
        lane2._assistant = _FakeAssistant(_workspace, client=assistant.client())
        reopened._harness_lane = lane2
        if reopened.current_session_id() != first:
            assert reopened.select_session(first)
        else:
            reopened._load_session()
        assert reopened.input_text() == TEXT, (
            "关窗重开后面板按新分支恢复不到刚撤回的原文")
    finally:
        if reopened is not None:
            _release(reopened)
        from shiboken6 import isValid

        if isValid(panel):
            _release(panel)


# ================================================================== F-04
def _busy_harness_panel(tmp_path):
    panel, lane, assistant, config, workspace = _make_panel(tmp_path)
    panel.set_input_text("先起一轮")
    panel.send_message()
    turn = lane.turn
    assert turn is not None and panel._busy
    return panel, lane, assistant, config, workspace, turn


def _pending_question_request(turn):
    raw = {
        "identity": {
            "profileId": turn.identity.profile_id,
            "backendId": turn.identity.backend_id,
            "sessionId": turn.identity.session_id,
            "branchId": turn.identity.branch_id,
            "turnId": turn.harness_turn_id,
            "operationId": "operation:q-final2",
            "requestId": "request:q-final2",
        },
        "questionId": QUESTION_ID,
        "questionRevision": 1,
        "question": "要不要继续这一轮？",
        "options": ["继续", "停"],
        "defaultAnswer": "继续",
        "operationId": "operation:q-final2",
        "requestId": "request:q-final2",
    }
    request = question_from_notification(raw)
    assert request is not None
    return request


@pytest.mark.parametrize("mode", ["enter", "ctrl_enter"])
def test_f04_pending_question_input_routes_to_question_respond(tmp_path, mode):
    panel, lane, assistant, _config, _workspace, turn = _busy_harness_panel(tmp_path)
    try:
        request = _pending_question_request(turn)
        lane.on_question(request)
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None and card.can_answer
        assert "输入框" in card.hint_text(), card.hint_text()

        panel.set_input_text(ANSWER)
        if mode == "enter":
            QTest.keyClick(panel.input, Qt.Key.Key_Return)
        else:
            panel._send_from_shortcut(panel)
        app.processEvents()

        answers = assistant.client().question_answers
        assert len(answers) == 1, (
            f"输入框 {mode} 没有走 question.respond：answers={answers!r} "
            f"queue={panel.queued_items()!r} steer={turn.steer_calls!r}")
        entry = answers[0]
        assert entry["questionId"] == QUESTION_ID
        assert entry["questionRevision"] == 1
        assert entry["answer"] == ANSWER
        assert entry["identity"]["turnId"] == WIRE_TURN
        assert card.status == question_mod.STATUS_ANSWERED
        assert card.answer_text() == ANSWER
        assert panel.queue_count() == 0, "回答不应排进回合队列"
        assert turn.steer_calls == [], "Ctrl+Enter/Enter 回答不应变成 steering"
        assert panel.input_text() == ""
    finally:
        _release(panel)


@pytest.mark.parametrize("mode", ["enter", "ctrl_enter"])
def test_f04_control_normal_busy_send_still_queues_or_steers(tmp_path, mode):
    panel, lane, assistant, _config, _workspace, turn = _busy_harness_panel(tmp_path)
    try:
        panel.set_input_text("普通追加")
        if mode == "enter":
            QTest.keyClick(panel.input, Qt.Key.Key_Return)
        else:
            panel._send_from_shortcut(panel)
        app.processEvents()

        assert assistant.client().question_answers == []
        if mode == "enter":
            assert panel.queue_count() == 1 and panel.queued_items() == ("普通追加",)
            assert turn.steer_calls == []
        else:
            assert turn.steer_calls == ["普通追加"]
            assert panel.queue_count() == 0
    finally:
        _release(panel)


@pytest.mark.parametrize("mode", ["enter", "ctrl_enter"])
def test_f04_failed_question_answer_keeps_input_and_status(tmp_path, mode):
    panel, lane, assistant, _config, _workspace, turn = _busy_harness_panel(tmp_path)
    try:
        lane.on_question(_pending_question_request(turn))
        _pump_deferred()
        card = lane.pending_question()
        assert card is not None and card.can_answer
        assistant.client().failure = "disconnected"

        panel.set_input_text(ANSWER)
        if mode == "enter":
            QTest.keyClick(panel.input, Qt.Key.Key_Return)
        else:
            panel._send_from_shortcut(panel)
        app.processEvents()

        assert assistant.client().question_answers == []
        assert panel.input_text() == ANSWER, "发送失败不得清空输入框"
        assert card.status == "" and card.can_answer, "发送失败不得把卡伪装成已答"
        assert "答复没发出去" in card.hint_text(), card.hint_text()
        assert panel.queue_count() == 0 and turn.steer_calls == []
    finally:
        _release(panel)


def test_f04_control_old_ask_answer_still_routes_to_ticket(tmp_path):
    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", session_mod.ENGINE_OFF)
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    answers: list = []

    class _Ticket:
        def __init__(self):
            self.closed = False

        def answer(self, value):
            answers.append(str(value))
            self.closed = True
            return True

    try:
        panel._ask_ticket = _Ticket()
        panel.set_input_text("旧 ask 的回答")
        panel.send_message()
        app.processEvents()
        assert answers == ["旧 ask 的回答"]
        assert panel.queue_count() == 0
        assert panel.input_text() == ""
    finally:
        _release(panel)
