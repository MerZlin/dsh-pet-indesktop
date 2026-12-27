# -*- coding: utf-8 -*-
"""Functional Close 盲审 F-02/F-04/F-05/F-06/F-08 修前回归（真实 Qt 面板/真实 Lane）。

覆盖 `REVIEW-FUNCTIONAL-CLOSE-DS-20261215.md` 的五项身份/收口缺陷：

* F-02：撤回前当前输入区未保存的正文/附件必须先按当前 ComposerOwner 落盘；
  blob 读不回且没有 payload 正文时不得清空输入、不得报成功；
* F-04：`on_fault` 后不得自动派发等待收口的已批准计划，不得清掉 fault 提示；
  队列保留并明确 hold，不自动派发；
* F-05：`_refresh_submit_uncertain` / `_submit_blocked` 在有 pending 时不得在
  GUI 线程调用在线身份（`history.memorySources`），须复用本地已知身份且不串 owner；
* F-06：删除前后台身份、`harness_digest` invalidate、人工核对 reconcile/repair、
  历史 task tree 身份、`rewind_for` 不得在 GUI 线程同步做在线身份/RPC；
  必须在 worker 或本地安全路径上，并保持目标 owner 不串；
* F-08：撤回光标恢复必须按 `ComposerOwner.draft_key` 打开草稿，而不是裸 session id。

不连真实 provider、不启动真实 pet-harness 子进程、不跑全量 pytest / Cargo / commit。
所有身份/RPC 替身都带可控延迟（或超时），真实 Qt 线程上记录调用线程与耗时。
C08 lane 终态由 `tests/test_assistant_close_remaining_regressions.py` 覆盖，此处不重复。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import attachment_ref  # noqa: E402
from pet.assistant import attachment_store  # noqa: E402
from pet.assistant import draft_store  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import plan_mode  # noqa: E402
from pet.assistant.panel import APPROVED_PLAN_INSTRUCTION  # noqa: E402
from pet.assistant.problem_notice import PROBLEM_FAULT  # noqa: E402
from pet.assistant.turn_queue import ComposerOwner  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessTimeout, SessionIdentity  # noqa: E402
from pet.harness_client.client import RecallReport  # noqa: E402
from tests import test_assistant_harness_attachments as harness  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _pump_deferred,
    _pump_until,
)

app = QApplication.instance() or QApplication([])

PROFILE = "profile:local"
BACKEND = "backend:local-harness"
MAIN_BRANCH = session_mod.BRANCH_DEFAULT
FORK_BRANCH = "branch:close-fork"
PRODUCT_TURN = "191ead05231641b081f9a1ffe66c3601"
WIRE_TURN = "turn:close-wire"
ANCHOR = "event:close-anchor"
TEXT = "把这句话撤回再改"
UNSENT = "unsent draft"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))
    monkeypatch.setattr(message_recall, "_MEMORY_BRANCHES", {})
    monkeypatch.setattr(message_recall, "_UNSAVED", set())
    message_recall.reset_in_flight()


# ------------------------------------------------------------------ 替身
def _intent_event(*, text: str = TEXT, preview: str | None = None):
    payload = {"preview": text if preview is None else preview,
               "intentKind": "user_message"}
    return SimpleNamespace(
        category="user_intent",
        identity=SimpleNamespace(turn_id=WIRE_TURN),
        envelope={"eventId": ANCHOR},
        payload=payload,
    )


class _RecallClient:
    """可控撤回传输替身：不建连接，可让 blob 读取失败。"""

    instance_id = "instance:close-identity"
    instance_epoch = 1
    failure = None

    def __init__(self) -> None:
        self.events: list = []
        self.recall_calls: list = []
        self.attach_calls: list = []
        self.call_records: list = []
        self.fail_blob = False
        self.blob_text = TEXT
        self.anchor_digest = ""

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
            anchor={"eventId": anchor_event_id,
                    "contentDigest": self.anchor_digest},
        )

    def read_rewind(self, identity, turn_id: str):
        return {"entries": []}

    def read_blob_text(self, digest: str) -> str:
        if self.fail_blob:
            raise TimeoutError("blob read timed out")
        return self.blob_text

    def attach(self, identity, **kwargs):
        self.attach_calls.append(identity)
        return SimpleNamespace(subscription_id="subscription:fake")

    def list_all_sessions(self, **kwargs):
        return []

    def call(self, method, params):
        self.call_records.append((method, dict(params or {})))
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        if method == "history.invalidate":
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)


class _DualFieldTurn:
    def __init__(self, identity, client, *, turn_id: str = PRODUCT_TURN,
                 harness_turn_id: str = WIRE_TURN, text: str = "",
                 kwargs: dict | None = None):
        self.identity = identity
        self.client = client
        self.turn_id = str(turn_id)
        self.harness_turn_id = str(harness_turn_id)
        self.text = str(text)
        self.kwargs = dict(kwargs or {})
        self.context = self.kwargs.get("context")
        self.submission = None
        self.steer_submission = None
        self.submitted = False
        self.started = False
        self.cancelled = False
        self.closed = False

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
        raise AssertionError(f"unexpected steer: {text!r}")

    def pending_approvals(self):
        return ()


class _RecallAssistant:
    backend_id = BACKEND

    def __init__(self, workspace, client=None) -> None:
        self.workspace = str(workspace)
        self.turns: list = []
        self._client = client if client is not None else _RecallClient()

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


class _SlowClient:
    """生产 `HarnessAssistant` 的脚本传输替身：延迟/超时并按线程记录调用。"""

    instance_id = "instance:close-identity"
    instance_epoch = 1
    profile_id = PROFILE
    backend_id = BACKEND
    failure = None
    connection_usable = True

    def __init__(self) -> None:
        self.delay = 0.0
        self.timeout = False
        self.authority_branch = MAIN_BRANCH
        self.events: list = []
        self.records: list[dict] = []
        self.background_calls: list[dict] = []
        self.invalidate_calls: list[dict] = []
        self.reconcile_calls: list[dict] = []
        self.repair_calls: list[dict] = []
        self.list_tasks_calls: list[dict] = []
        self._lock = threading.Lock()

    def _gui(self) -> bool:
        return QThread.currentThread() == app.thread()

    def _record(self, bucket: list, name: str, **extra) -> None:
        row = {"name": name, "gui": self._gui(), **extra}
        with self._lock:
            self.records.append(row)
            bucket.append(row)

    def _wait(self) -> None:
        if not self.delay:
            return
        threading.Event().wait(self.delay)

    def clear_records(self) -> None:
        with self._lock:
            self.records.clear()
            self.background_calls.clear()
            self.invalidate_calls.clear()
            self.reconcile_calls.clear()
            self.repair_calls.clear()
            self.list_tasks_calls.clear()

    def reset_delay(self) -> None:
        self.delay = 0.0
        self.timeout = False

    def call(self, method, params, *, timeout=None):
        if method == "history.memorySources":
            self._record([], "history.memorySources")
            self._wait()
            if self.timeout:
                raise HarnessTimeout("history.memorySources did not answer in time")
            return {
                "kind": "historyMemorySources",
                "authority": {"available": True,
                              "currentBranchId": self.authority_branch},
                "sources": [],
            }
        if method == "history.invalidate":
            wire = dict((params or {}).get("identity") or {})
            row = {"name": "history.invalidate", "gui": self._gui(),
                   "identity": wire, "mode": (params or {}).get("mode")}
            with self._lock:
                self.records.append(row)
                self.invalidate_calls.append(row)
            self._wait()
            if self.timeout:
                raise HarnessTimeout("history.invalidate did not answer in time")
            return {"kind": "historyInvalidated", "invalidated": True}
        raise AssertionError(method)

    def subscribe(self, callback):
        return lambda: None

    def list_all_sessions(self, **kwargs):
        return []

    def projection(self, identity):
        return SimpleNamespace(events=tuple(self.events), applied_sequence=0,
                               history_revision=(0, -1))

    def background_list(self, identity, **_kwargs):
        row = {"name": "background_list", "gui": self._gui(),
               "session_id": str(identity.session_id),
               "branch_id": str(identity.branch_id)}
        with self._lock:
            self.records.append(row)
            self.background_calls.append(row)
        return SimpleNamespace(owner_session_id=str(identity.session_id),
                               running_count=0, processes=())

    def reconcile_operation(self, identity, *, turn_id="", operation_id="",
                            resolved_state="", note=""):
        wire = identity.to_wire(instance_id=self.instance_id,
                                instance_epoch=self.instance_epoch)
        row = {"name": "reconcile_operation", "gui": self._gui(),
               "identity": wire, "turn_id": turn_id,
               "operation_id": operation_id,
               "resolved_state": resolved_state, "note": note}
        with self._lock:
            self.records.append(row)
            self.reconcile_calls.append(row)
        self._wait()
        if self.timeout:
            raise HarnessTimeout("operation.reconcile did not answer in time")
        return {"kind": "operationReconcile", "accepted": True}

    def repair_history(self, identity, *, from_sequence=0, max_pages=1,
                       timeout=None, **_kwargs):
        wire = identity.to_wire(instance_id=self.instance_id,
                                instance_epoch=self.instance_epoch)
        row = {"name": "repair_history", "gui": self._gui(),
               "identity": wire, "from_sequence": from_sequence,
               "max_pages": max_pages}
        with self._lock:
            self.records.append(row)
            self.repair_calls.append(row)
        self._wait()
        if self.timeout:
            raise HarnessTimeout("history.repair did not answer in time")
        return {"kind": "historyRepaired", "repaired": True}

    def list_tasks(self, identity, *, turn_id="", **_kwargs):
        wire = identity.to_wire(instance_id=self.instance_id,
                                instance_epoch=self.instance_epoch)
        row = {"name": "list_tasks", "gui": self._gui(),
               "identity": wire, "turn_id": turn_id}
        with self._lock:
            self.records.append(row)
            self.list_tasks_calls.append(row)
        return SimpleNamespace(children=())

    def close(self):
        return None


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
    assistant = _RecallAssistant(workspace, client=client)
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


def _two_local_sessions(panel) -> tuple[str, str]:
    first = panel.current_session_id()
    assert first and panel.store.save(panel.session)
    panel.new_session()
    _pump_deferred()
    second = panel.current_session_id()
    assert second and second != first and panel.store.save(panel.session)
    panel.store.flush()
    assert panel.select_session(first)
    return first, second


@pytest.fixture
def live(tmp_path, monkeypatch):
    panel, lane, _fake, workspace = harness._panel(
        tmp_path, assistant_harness_engine=session_mod.ENGINE_OFF)
    panel.config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    client = _SlowClient()
    assistant = session_mod.HarnessAssistant(
        panel.config, workspace=workspace, script="unused")
    assistant._client = client
    monkeypatch.setattr(
        assistant, "client",
        lambda: assistant._client if assistant._client is not None else None)
    monkeypatch.setattr(assistant, "available",
                        lambda: assistant._client is not None)
    monkeypatch.setattr(lane, "refresh_background_services", lambda: True)
    lane._assistant = assistant
    try:
        yield panel, lane, assistant, client
    finally:
        client.reset_delay()
        assistant._client = None
        harness._release(panel)


def _gui_history(records) -> list[dict]:
    return [row for row in records
            if row.get("name") == "history.memorySources" and row.get("gui")]


# ================================================================== F-02
def _recall_fixture(tmp_path):
    panel, lane, assistant, config, workspace = _make_panel(tmp_path)
    client = assistant.client()
    client.events = [_intent_event()]
    online_session = lane.harness_session_id()
    identity = SessionIdentity(PROFILE, BACKEND, online_session, MAIN_BRANCH)
    turn = _DualFieldTurn(identity, client)
    lane.turn = turn
    return panel, lane, assistant, config, workspace, turn, online_session


def test_f02_recall_preserves_unsent_input_and_attachment_under_current_owner(tmp_path):
    panel, lane, _assistant, config, _workspace, _turn, online_session = _recall_fixture(tmp_path)
    try:
        old_doc = tmp_path / "未发送附件.txt"
        old_doc.write_text("尚未发出的附件", encoding="utf-8")
        orig_doc = tmp_path / "原消息附件.txt"
        orig_doc.write_text("原消息里的附件", encoding="utf-8")
        ledger = attachment_store.AttachmentLedger(config, online_session)
        recorded = ledger.record(
            turn_id=PRODUCT_TURN, text=TEXT, display_text=TEXT, paths=[orig_doc])
        assert recorded.accepted, recorded.reason
        anchor = (PROFILE, BACKEND, online_session, MAIN_BRANCH, WIRE_TURN)
        assert ledger.bind_harness(PRODUCT_TURN, anchor)

        assert panel.add_attachments([old_doc])
        panel.set_input_text(UNSENT)
        panel._set_composer_cursor(3)
        old_owner = ComposerOwner(online_session, MAIN_BRANCH)

        outcome = message_recall.recall_message(
            panel, turn_id=WIRE_TURN, anchor_event_id=ANCHOR)
        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert panel.input_text() == TEXT
        new_owner = ComposerOwner(online_session, FORK_BRANCH)

        old_read = _store_for(config, old_owner).read()
        assert old_read.state == draft_store.READ_OK and old_read.draft is not None, (
            "撤回前未保存输入必须先按当前 owner 落盘，旧 owner 草稿不应消失")
        assert old_read.draft.text == UNSENT, old_read.draft
        assert old_read.draft.cursor_pos == 3
        assert attachment_ref.resolve(old_read.draft.refs[0]).ok
        assert [ref.name for ref in old_read.draft.refs] == [old_doc.name], (
            f"旧 owner 草稿必须保留原未发送附件，实际 {old_read.draft.refs!r}")

        fork_read = _store_for(config, new_owner).read()
        assert fork_read.state == draft_store.READ_OK and fork_read.draft is not None
        assert fork_read.draft.text == TEXT
        fork_names = [ref.name for ref in fork_read.draft.refs]
        assert orig_doc.name in fork_names, (
            f"新分支草稿丢了原消息附件：{fork_names!r}")
        assert old_doc.name not in fork_names, (
            f"原输入区未发送附件串进了新分支草稿：{fork_names!r}")
        assert old_doc.name not in [Path(p).name for p in panel.attachment_paths], (
            f"托盘仍残留未发送旧附件：{panel.attachment_paths!r}")
    finally:
        _release(panel)


def test_f02_blob_failure_never_clears_input_or_reports_success(tmp_path):
    panel, lane, assistant, config, _workspace, _turn, online_session = _recall_fixture(tmp_path)
    try:
        assistant.client().events = [_intent_event(text="", preview="")]
        assistant.client().anchor_digest = "sha256:" + "c" * 64
        assistant.client().fail_blob = True
        panel.set_input_text("保留我的输入")
        old_owner = ComposerOwner(online_session, MAIN_BRANCH)

        outcome = message_recall.recall_message(
            panel, turn_id=WIRE_TURN, anchor_event_id=ANCHOR)

        assert outcome.status not in (message_recall.STATUS_OK,
                                      message_recall.STATUS_RESTORED_UNSAVED), (
            f"原文读不回来仍报成功：status={outcome.status!r} reason={outcome.reason!r}")
        assert not outcome.restored and not outcome.ok
        assert panel.input_text() == "保留我的输入", (
            f"blob 读失败清空了用户原有输入：{panel.input_text()!r}")
        old_read = _store_for(config, old_owner).read()
        if old_read.state == draft_store.READ_OK and old_read.draft is not None:
            assert old_read.draft.text != "", "blob 失败不得把原 owner 草稿写成空"
        assert "已撤回这一条" not in panel.attachment_notice_text(), (
            f"失败路径仍向用户报撤回成功：{panel.attachment_notice_text()!r}")
    finally:
        _release(panel)


@pytest.mark.parametrize('blob', [None, '', '  '], ids=['timeout', 'empty', 'blank'])
def test_f02_missing_original_preserves_editor_and_both_drafts(tmp_path, blob):
    panel, lane, assistant, config, _, _, session = _recall_fixture(tmp_path)
    try:
        client = assistant.client()
        client.events[0].payload.update(userTextVersion=1, userTextRef={'digest': 'original'})
        client.fail_blob = blob is None
        client.blob_text = blob
        old, original = tmp_path / 'old.txt', tmp_path / 'original.txt'
        for doc in (old, original):
            doc.write_text(doc.name, encoding='utf-8')
        ledger = attachment_store.AttachmentLedger(config, session)
        assert ledger.record(turn_id=PRODUCT_TURN, text=TEXT, display_text=TEXT,
                             paths=[original]).accepted
        assert ledger.bind_harness(PRODUCT_TURN, (PROFILE, BACKEND, session, MAIN_BRANCH, WIRE_TURN))
        assert panel.add_attachments([old])
        panel.set_input_text(UNSENT)
        panel._set_composer_cursor(2)
        owner = panel._composer_owner()
        store = panel._draft_store()
        fork = _store_for(config, ComposerOwner(session, FORK_BRANCH))
        assert store.write('盘上的旧稿').saved and fork.write('已有的分支稿').saved
        before = store.path.read_bytes(), fork.path.read_bytes(), panel._composer_state()

        outcome = message_recall.recall_message(panel, turn_id=WIRE_TURN)

        assert outcome.status == message_recall.STATUS_FAILED and not outcome.restored
        assert '原文' in outcome.reason and outcome.reason in panel.attachment_notice_text()
        assert not client.attach_calls and not message_recall.current_branch(config, session)
        assert lane.composer_owner() == owner and panel._draft_store() is store
        assert (store.path.read_bytes(), fork.path.read_bytes(), panel._composer_state()) == before
    finally:
        _release(panel)


@pytest.mark.parametrize('failure', ['io', 'too_long'])
def test_f02_cannot_save_current_draft_keeps_editor(tmp_path, monkeypatch, failure):
    panel, _, _, config, _, _, session = _recall_fixture(tmp_path)
    try:
        store = panel._draft_store()
        if failure == 'io':
            monkeypatch.setattr(store, 'write', lambda *a, **k: draft_store.DraftWrite(False))
            panel.set_input_text(UNSENT)
        else:
            panel.set_input_text('x' * (draft_store.MAX_DRAFT_TEXT_BYTES + 1))
        before = panel._composer_state()
        outcome = message_recall.recall_message(panel, turn_id=WIRE_TURN)
        assert outcome.status == message_recall.STATUS_FAILED
        assert panel._composer_state() == before and panel._draft_store() is store
        assert not message_recall.current_branch(config, session)
        assert '草稿' in panel.attachment_notice_text()
    finally:
        _release(panel)


# ================================================================== F-04
def test_f04_fault_with_pending_approved_plan_never_auto_dispatches_or_clears_fault(tmp_path):
    panel, lane, assistant, config, _workspace = _make_panel(tmp_path)
    try:
        session_id = panel.current_session_id()
        plan_mode.enter(config, session_id)
        snapshot = plan_mode.submit(config, session_id, ("读取现有说明", "核对目录清单"))
        assert snapshot.state == plan_mode.STATE_AWAITING_APPROVAL

        panel.set_input_text("先起一轮")
        panel.send_message()
        assert lane.turn is not None and panel._busy
        assert len(assistant.turns) == 1

        said = panel.approve_plan()
        assert "等它收口" in said, said
        assert panel._pending_plan_start is not None

        lane.on_fault(session_mod.TurnFault(
            session_mod.FAULT_TRANSPORT, ConnectionError("consumer disconnected")))
        _pump_until(lambda: False, 0.08)
        app.processEvents()

        assert not any(t.text == APPROVED_PLAN_INSTRUCTION for t in assistant.turns), (
            f"fault 后自动派发了已批准计划：{[t.text for t in assistant.turns]!r}")
        assert len(assistant.turns) == 1, (
            f"fault 后自动派发了新回合：{[t.text for t in assistant.turns]!r}")
        assert not panel._busy
        assert lane.fault is not None, "fault 被新派发清掉了"
        assert PROBLEM_FAULT in panel._problems, (
            f"fault 提示被清掉了：{dict(panel._problems)!r}")
        assert panel.state_label.property("state") == lane_mod.STATE_UNCONFIRMED
        assert "未确认" in panel.state_text()
        assert panel._pending_plan_start is None and lane.can_reconnect()
        assert panel.plan_state() == plan_mode.STATE_EXECUTING
        from pet.assistant.problem_notice import PROBLEM_PLAN_START

        assert "你按了停止" not in panel._problems[PROBLEM_PLAN_START][1]
        panel.set_input_text("继续")
        panel.send_message()
        assert [t.text for t in assistant.turns] == ["先起一轮", "继续"]
    finally:
        _release(panel)


def test_f04_fault_holds_queue_and_keeps_fault_notice(tmp_path):
    panel, lane, assistant, _config, _workspace = _make_panel(tmp_path)
    try:
        panel.set_input_text("先起一轮")
        panel.send_message()
        assert lane.turn is not None and panel._busy
        assert len(assistant.turns) == 1
        panel.set_input_text("排队消息")
        assert panel.queue_message()
        assert panel.queue_count() == 1

        lane.on_fault(session_mod.TurnFault(
            session_mod.FAULT_TRANSPORT, ConnectionError("consumer disconnected")))
        _pump_until(lambda: False, 0.08)
        app.processEvents()

        assert len(assistant.turns) == 1, (
            f"fault 后自动派发了排队消息：{[t.text for t in assistant.turns]!r}")
        assert panel.queue_count() == 1 and panel.queued_items() == ("排队消息",), (
            "fault 后排队消息不得被自动派发或静默丢弃")
        assert panel.queue_held(), "fault 后队列应保持明确 hold，等待用户处理"
        assert lane.fault is not None and PROBLEM_FAULT in panel._problems
        assert panel.state_label.property("state") == lane_mod.STATE_UNCONFIRMED
        assert lane.can_reconnect() and panel.release_queued()
        assert [t.text for t in assistant.turns] == ["先起一轮", "排队消息"]
        assert panel._busy and not panel.queue_count()
    finally:
        _release(panel)


# ================================================================== F-05
@pytest.mark.parametrize("timeout", [False, True], ids=["slow", "timeout"])
def test_f05_refresh_submit_uncertain_uses_local_identity_without_gui_query(
        live, timeout):
    panel, lane, _assistant, client = live
    client.timeout = timeout
    client.delay = 0.30
    session = lane._selected_session_id()
    online = session_mod.session_token(session)
    assert message_recall.remember_branch(panel.config, online, FORK_BRANCH)
    identity = SessionIdentity(PROFILE, BACKEND, online, FORK_BRANCH)
    lane.turn = _DualFieldTurn(identity, client, harness_turn_id="turn:live")
    panel._pending_submissions = {identity: lane_mod.PendingSubmission("submission:f05")}
    panel._harness_submit_uncertain = True
    client.clear_records()

    started = time.perf_counter()
    blocked = lane._refresh_submit_uncertain(notice="原提交仍待核对", kind="failed")
    elapsed = time.perf_counter() - started

    assert blocked is True, "pending 属于当前已知 owner，闸门必须继续拦截"
    assert elapsed < 0.20, (
        f"pending 核对在 GUI 线程等待在线身份 {elapsed:.3f}s；records={client.records!r}")
    assert _gui_history(client.records) == []
    assert identity in panel._pending_submissions
    assert panel._harness_submit_uncertain is True


def test_f05_submit_blocked_keeps_owner_and_never_queries_gui_or_blocks_other_owner(live, monkeypatch):
    panel, lane, assistant, client = live
    submissions = []
    monkeypatch.setattr(assistant, 'submit_turn', lambda *a, **kw: submissions.append((a, kw)))
    local_a, local_b = _two_local_sessions(panel)
    assert panel.select_session(local_a)
    online_a = session_mod.session_token(local_a)
    assert message_recall.remember_branch(panel.config, online_a, FORK_BRANCH)
    identity_a = SessionIdentity(PROFILE, BACKEND, online_a, FORK_BRANCH)
    panel._pending_submissions = {identity_a: "submission:pending-a"}
    panel._harness_submit_uncertain = True
    lane.turn = _DualFieldTurn(identity_a, client, harness_turn_id="turn:live")
    client.timeout = False
    client.delay = 0.30
    client.clear_records()

    started = time.perf_counter()
    assert lane._submit_blocked() is True
    elapsed = time.perf_counter() - started
    assert elapsed < 0.20, (
        f"_submit_blocked 在 GUI 线程阻塞 {elapsed:.3f}s；records={client.records!r}")
    assert _gui_history(client.records) == []

    # 切到 B：A 的 pending 不得拦 B，也不得被清掉；身份只用本地，不能向 A 的在线身份查询。
    assert panel.select_session(local_b)
    client.clear_records()
    started = time.perf_counter()
    blocked_b = lane._submit_blocked()
    elapsed_b = time.perf_counter() - started
    assert blocked_b is False, "B 没有 pending，却被 A 的 pending 拦住"
    assert elapsed_b < 0.20, f"切到 B 后仍在 GUI 等待身份 {elapsed_b:.3f}s"
    assert _gui_history(client.records) == []
    assert panel._pending_submissions.get(identity_a) == "submission:pending-a"
    assert submissions == []


def test_projection_contract_is_tuple_and_current_lineage_paths_run(live):
    _panel, lane, _assistant, client = live
    session = lane.harness_session_id()
    main = SessionIdentity(PROFILE, BACKEND, session, MAIN_BRANCH)
    fork = SessionIdentity(PROFILE, BACKEND, session, FORK_BRANCH)
    revision = client.projection(main).history_revision
    assert isinstance(revision, tuple) and len(revision) == 2, revision
    assert all(type(part) is int for part in revision), revision
    page = TranscriptPage(events=(), turns=(), view=None, high_watermark=0,
                          client=client, identity=main, history_revision=revision)
    assert page.is_current()
    assert harness_sessions._uses_lineage(main, revision) is False
    assert harness_sessions._uses_lineage(fork, revision) is True


@pytest.mark.parametrize('source', ['pager', 'old-client', 'offline', 'recalled', 'settled'])
def test_pending_owner_ignores_foreign_receipt_and_old_connection(live, source):
    panel, lane, assistant, client = live
    session = lane.harness_session_id()
    main = SessionIdentity(PROFILE, BACKEND, session, MAIN_BRANCH)
    fork = SessionIdentity(PROFILE, BACKEND, session, FORK_BRANCH)
    if source == 'pager':
        lane._history_surface().watch_turn(client, fork)
    else:
        assert message_recall.remember_branch(panel.config, session, FORK_BRANCH)
        lane.turn = _DualFieldTurn(main, client)
        lane._history_surface().watch_turn(client, main)
        if source in ('recalled', 'settled'):
            lane.note_recalled_branch(session, WIRE_TURN, FORK_BRANCH)
            if source == 'settled':
                lane.turn = None
        else:
            assistant._client = None if source == 'offline' else _SlowClient()
    pending = {main: 'submission:main', fork: 'submission:fork'}
    panel._pending_submissions = pending.copy()
    event = SimpleNamespace(category='user_intent', identity=SimpleNamespace(session=lambda: main),
                            payload={'submissionId': pending[main]})
    page = TranscriptPage(
        events=(event,), turns=(), view=None, high_watermark=0,
        client=client, identity=main,
        history_revision=client.projection(main).history_revision)
    client.clear_records()
    assert lane._submit_blocked(page)
    assert panel._pending_submissions == pending
    assert dict(panel._pending_status.entries) == {fork: pending[fork]}
    del panel._pending_submissions[fork]
    assert not lane._submit_blocked()
    assert not panel._harness_submit_uncertain and not _gui_history(client.records)


# ================================================================== F-06
def test_f06_delete_background_identity_is_local_or_worker_and_targets_exact_owner(live):
    panel, lane, _assistant, client = live
    local_a, local_b = _two_local_sessions(panel)
    assert panel.select_session(local_b)
    target_a = session_mod.session_token(local_a)
    client.delay = 0.30
    client.timeout = False
    client.clear_records()

    stopped = panel._has_running_background_services(lane, target_a)

    assert stopped is False, "目标会话没有后台服务，不应 fail-closed 到拒删"
    assert all(not row["gui"] for row in client.records
               if row["name"] == "history.memorySources"), (
        f"删除前后台身份在 GUI 线程同步查询：{client.records!r}")
    assert client.background_calls, "background_list 没有被调用"
    assert all(not row["gui"] for row in client.background_calls), client.background_calls
    assert all(row["session_id"] == target_a for row in client.background_calls), (
        f"删除前身份串到别的 owner：{client.background_calls!r}")


@pytest.mark.parametrize("mode", ["delete", "clear"])
def test_f06_harness_digest_invalidate_off_gui_and_uses_target_owner(live, mode):
    panel, lane, _assistant, client = live
    local_a, local_b = _two_local_sessions(panel)
    assert panel.select_session(local_b)
    target_a = session_mod.session_token(local_a)
    assert message_recall.remember_branch(panel.config, target_a, FORK_BRANCH)
    client.delay = 0.30
    client.timeout = False
    client.clear_records()

    ok = lane.invalidate_history(local_a, mode)

    assert ok is True
    assert wait_for_qt(lambda: bool(client.invalidate_calls), budget=5), client.records
    call = client.invalidate_calls[-1]
    assert call["gui"] is False, (
        f"history.invalidate 在 GUI 线程同步发出：{client.records!r}")
    assert call["identity"]["sessionId"] == target_a, call
    assert call["identity"]["branchId"] == FORK_BRANCH, (
        f"invalidate 身份没按目标 owner 本地分支解析：{call!r}")
    assert call["mode"] == mode
    assert _gui_history(client.records) == [], (
        f"invalidate 路径在 GUI 线程查询在线身份：{client.records!r}")


def test_f06_confirm_reconcile_moves_identity_and_rpc_off_gui_with_target_owner(live):
    panel, lane, assistant, client = live
    local = panel.current_session_id()
    online = session_mod.session_token(local)
    assert message_recall.remember_branch(panel.config, online, FORK_BRANCH)
    identity = SessionIdentity(PROFILE, BACKEND, online, FORK_BRANCH)
    lane.turn = _DualFieldTurn(identity, client, harness_turn_id="turn:rec")
    lane.last_view = SimpleNamespace(
        turn_id="turn:rec", reconcile_pending=(), reconcile_records=(),
        unknown_facts=(), can_continue=False, terminal_state="",
        reason_codes=())
    client.delay = 0.25
    client.timeout = False
    client.clear_records()

    ok = lane.confirm_reconcile(
        {"operationId": "op:rec", "turnId": "turn:rec"},
        "committed", "我核对过输出文件")

    assert ok is True
    assert wait_for_qt(
        lambda: bool(client.reconcile_calls) and bool(client.repair_calls),
        budget=5), client.records
    reconcile = client.reconcile_calls[-1]
    repair = client.repair_calls[-1]
    assert reconcile["gui"] is False, (
        f"operation.reconcile 在 GUI 线程同步调用：{client.records!r}")
    assert repair["gui"] is False, (
        f"repair_history 在 GUI 线程同步调用：{client.records!r}")
    assert reconcile["identity"]["sessionId"] == online, reconcile
    assert reconcile["identity"]["branchId"] == FORK_BRANCH, (
        f"reconcile 身份串到别的分支/owner：{reconcile!r}")
    assert repair["identity"]["sessionId"] == online, repair
    assert repair["identity"]["branchId"] == FORK_BRANCH, repair
    assert reconcile["operation_id"] == "op:rec"
    assert reconcile["resolved_state"] == "committed"
    assert reconcile["note"] == "我核对过输出文件"
    assert _gui_history(client.records) == [], (
        f"人工核对在 GUI 线程查询在线身份：{client.records!r}")


def test_f06_reconcile_historical_main_uses_one_view_owner_through_refresh(live, monkeypatch):
    panel, lane, _assistant, client = live
    local_a, local_b = _two_local_sessions(panel)
    assert panel.select_session(local_b)
    online_a = session_mod.session_token(local_a)
    assert message_recall.remember_branch(panel.config, online_a, FORK_BRANCH)
    lane.last_view = SimpleNamespace(session_id=online_a, branch_id=MAIN_BRANCH, turn_id='turn:a')
    reads = []
    projection = client.projection

    def read(identity):
        reads.append((identity.session_id, identity.branch_id, client._gui()))
        return projection(identity)

    monkeypatch.setattr(client, 'projection', read)
    client.clear_records()
    assert lane.confirm_reconcile({'operationId': 'op:a'}, 'unknown', '无法确认')
    assert client.reconcile_calls[0]['turn_id'] == 'turn:a'
    for call in client.reconcile_calls + client.repair_calls:
        assert call['identity']['sessionId'] == online_a
        assert call['identity']['branchId'] == MAIN_BRANCH
        assert not call['gui']
    assert reads == [(online_a, MAIN_BRANCH, False)] * 2
    assert not any(row['name'] == 'history.memorySources' for row in client.records)
    panel._set_state('B 的状态', kind='')
    client.timeout = True
    assert not lane.confirm_reconcile({'operationId': 'op:other'}, 'unknown', '仍未确认')
    assert client.reconcile_calls[-1]['identity']['sessionId'] == online_a
    assert panel.state_text() == 'B 的状态'


def test_f06_reconcile_card_cannot_write_to_replacement_context(live):
    _panel, lane, _assistant, client = live
    item = {'operationId': 'op:old', 'turnId': 'turn:old'}
    lane.last_view = SimpleNamespace(session_id=lane.harness_session_id(), branch_id=MAIN_BRANCH,
                                     turn_id='turn:old', terminal_state='', reconcile_pending=(item,))
    assert lane._show_reconcile_card(lane.last_view)
    card = lane._reconcile_card
    card.note_edit.setText('旧回合的说明')
    assert card.confirm_button.isEnabled()
    lane.clear_turn_context()
    lane.last_view = SimpleNamespace(turn_id='turn:new')
    card.confirm_button.click()
    assert not client.reconcile_calls and not client.repair_calls
    assert lane.last_view.turn_id == 'turn:new'


def test_f06_reconcile_late_failure_keeps_replacement_view_and_state(live, monkeypatch):
    from PySide6.QtCore import QTimer

    panel, lane, _assistant, client = live
    lane.last_view = SimpleNamespace(turn_id='turn:old')
    replacement = SimpleNamespace(turn_id='turn:new')
    switched = threading.Event()

    def refuse(*args, **kwargs):
        if not client._gui():
            assert switched.wait(5)
        raise RuntimeError('not_attached')

    def switch():
        lane.clear_turn_context()
        lane.last_view = replacement
        panel._set_state('新会话状态', kind='')
        switched.set()

    monkeypatch.setattr(client, 'reconcile_operation', refuse)
    QTimer.singleShot(0, switch)
    assert not lane.confirm_reconcile({'operationId': 'op:old'}, 'unknown', '无法确认')
    assert switched.is_set() and lane.last_view is replacement
    assert panel.state_text() == '新会话状态'


def test_f06_historical_task_tree_identity_uses_view_owner_without_gui_query(live):
    panel, lane, _assistant, client = live
    local_a, local_b = _two_local_sessions(panel)
    assert panel.select_session(local_b)
    online_a = session_mod.session_token(local_a)
    # 当前 A 登记在 fork 分支，但历史视图钉在 MAIN_BRANCH：不得借用当前分支/当前会话。
    assert message_recall.remember_branch(panel.config, online_a, FORK_BRANCH)
    spawn_row = {
        "tool_name": "task.spawn",
        "summary": ("child task:7-0001 is spawned (2 request(s) reserved, "
                    "600000 ms wall clock, 300000 ms tool time)"),
        "outcome": "succeeded",
        "operation_id": "op-spawn",
        "turn_id": "turn:hist",
    }
    view = SimpleNamespace(
        tools=(spawn_row,), tools_all=(), turn_id="turn:hist",
        session_id=online_a, branch_id=MAIN_BRANCH, is_terminal=False)
    lane.turn = None
    client.delay = 0.30
    client.timeout = False
    client.clear_records()

    started = time.perf_counter()
    lane._sync_task_tree(view)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.20, (
        f"_sync_task_tree 在 GUI 线程同步查询历史身份 {elapsed:.3f}s；"
        f"records={client.records!r}")
    assert _gui_history(client.records) == []
    assert wait_for_qt(lambda: bool(client.list_tasks_calls), budget=5), client.records
    call = client.list_tasks_calls[-1]
    assert call["identity"]["sessionId"] == online_a, (
        f"历史 task tree 身份串到当前会话：{call!r}")
    assert call["identity"]["branchId"] == MAIN_BRANCH, (
        f"历史 task tree 身份串到当前 fork 分支：{call!r}")
    assert call["turn_id"] == "turn:hist"
    assert call["gui"] is False


def test_f06_rewind_for_uses_local_current_owner_without_gui_query(live):
    panel, lane, _assistant, client = live
    local = panel.current_session_id()
    online = session_mod.session_token(local)
    assert message_recall.remember_branch(panel.config, online, FORK_BRANCH)
    identity = SessionIdentity(PROFILE, BACKEND, online, FORK_BRANCH)
    lane.turn = _DualFieldTurn(identity, client, harness_turn_id="turn:rew")
    client.delay = 0.30
    client.timeout = False
    client.clear_records()

    started = time.perf_counter()
    sink = lane.rewind_for("turn:rew")
    elapsed = time.perf_counter() - started

    assert sink is not None
    assert elapsed < 0.20, (
        f"rewind_for 在 GUI 线程同步查询身份 {elapsed:.3f}s；records={client.records!r}")
    assert _gui_history(client.records) == []
    assert sink.identity.session_id == online, sink.identity
    assert sink.identity.branch_id == FORK_BRANCH, (
        f"rewind_for 身份没跟当前 owner 分支：{sink.identity!r}")
    assert sink.turn_id == "turn:rew"
    assert sink.client is client


# ================================================================== F-08
@pytest.mark.parametrize('main, fork, expected', [
    (1, 0, 0), (None, 2, 2), (None, None, len(TEXT)),
])
def test_f08_fork_cursor_precedes_main_and_ignores_bare_session(tmp_path, main, fork, expected):
    panel, _, _, config, _, _, session = _recall_fixture(tmp_path)
    try:
        for branch, cursor in ((MAIN_BRANCH, main), (FORK_BRANCH, fork)):
            if cursor is not None:
                store = _store_for(config, ComposerOwner(session, branch))
                assert store.write(TEXT, cursor_pos=cursor).saved
        assert draft_store.DraftStore(config, panel.current_session_id()).write(TEXT, cursor_pos=3).saved
        outcome = message_recall.recall_message(panel, turn_id=WIRE_TURN)
        assert outcome.ok and outcome.cursor == panel.input.textCursor().position() == expected
        assert panel._draft_store().read().draft.cursor_pos == expected
    finally:
        _release(panel)


def test_f08_cursor_reads_branch_draft_by_composer_owner_draft_key(tmp_path):
    panel, lane, _assistant, config, _workspace, _turn, online_session = _recall_fixture(tmp_path)
    try:
        assistant_client = lane.assistant().client()
        assistant_client.blob_text = "abc"
        assistant_client.anchor_digest = "sha256:" + "d" * 64
        assistant_client.events = [_intent_event(text="abc", preview="")]
        panel.set_input_text("")
        owner = ComposerOwner(online_session, MAIN_BRANCH)
        written = _store_for(config, owner).write("abc", cursor_pos=1)
        assert written.saved
        assert owner.draft_key != online_session, "生产分支键必须是哈希后的 draft_key"

        outcome = message_recall.recall_message(
            panel, turn_id=WIRE_TURN, anchor_event_id=ANCHOR)

        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert outcome.text == "abc"
        assert outcome.cursor == 1, (
            f"撤回光标按裸 session 读了草稿（期望 1，实际 {outcome.cursor}）")
        assert panel.input_text() == "abc"
        assert panel.input.textCursor().position() == 1
    finally:
        _release(panel)


# ================================================================== F-03 (click)
class _SlowRecallClient(_RecallClient):
    """撤回传输替身：按线程记录并可选延时，用来证明点击不阻塞 GUI 线程。"""

    def __init__(self) -> None:
        super().__init__()
        self.delay = 0.0
        self.records: list = []

    def _note(self, name: str) -> None:
        self.records.append({"name": name,
                             "gui": QThread.currentThread() == app.thread()})
        if self.delay:
            threading.Event().wait(self.delay)

    def call(self, method, params):
        if method == "history.memorySources":
            self._note("history.memorySources")
            return {"kind": "historyMemorySources",
                    "authority": {"available": True,
                                  "currentBranchId": MAIN_BRANCH},
                    "sources": []}
        return super().call(method, params)

    def recall(self, identity, *, anchor_event_id: str, turn_id: str = ""):
        self._note("turn.recall")
        return super().recall(identity, anchor_event_id=anchor_event_id, turn_id=turn_id)

    def read_blob_text(self, digest: str) -> str:
        self._note("blob.read")
        return super().read_blob_text(digest)


class _OnlineRecallAssistant(_RecallAssistant):
    """像真实 `HarnessAssistant`：未指定分支时在线查当前头（history.memorySources）。"""

    def identity(self, session_id, branch_id: str = "") -> SessionIdentity:
        from dataclasses import replace

        base = SessionIdentity(PROFILE, BACKEND,
                               session_mod.session_token(session_id),
                               str(branch_id or MAIN_BRANCH))
        if branch_id:
            return base
        head = message_recall.resolve_harness_branch(self._client, base)
        return base if head == base.branch_id else replace(base, branch_id=head)


def _text_ref_event(*, digest: str = "sha256:" + "e" * 64, text: str = TEXT):
    return SimpleNamespace(
        category="user_intent",
        identity=SimpleNamespace(turn_id=WIRE_TURN),
        envelope={"eventId": ANCHOR},
        payload={"intentKind": "user_message",
                 "userTextVersion": 1,
                 "userTextRef": {"digest": digest, "preview": text}},
    )


def test_f03_perform_runs_recall_off_gui_thread_and_stays_responsive(tmp_path):
    """F-03：点击撤回不得在 GUI 线程同步做 identity/memorySources/recall/read_blob。

    修前：`perform` 直接在 GUI 线程上跑 `assistant.identity`（history.memorySources）、
    `turn.recall`、`read_blob`，事件循环被阻塞（定时器一次都不触发）。修后：这些调用
    全部在 worker 线程完成，GUI 事件循环持续运转，输入区照常填回原文。
    """
    from PySide6.QtCore import QTimer

    from pet.assistant import recall_action

    client = _SlowRecallClient()
    panel, lane, _assistant, config, _workspace = _make_panel(tmp_path, client=client)
    lane._assistant = _OnlineRecallAssistant(_workspace, client=client)
    try:
        client.events = [_text_ref_event()]
        panel.set_input_text(TEXT)
        panel.send_message()
        bubble = next(b for b in panel._bubbles if b.role == "user")
        client.records.clear()
        client.delay = 0.02
        ticks: list = []
        timer = QTimer(panel)
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        try:
            outcome = recall_action.perform(bubble)
        finally:
            timer.stop()
            client.delay = 0.0

        assert outcome.status == message_recall.STATUS_OK, outcome.reason
        assert panel.input_text() == TEXT
        names = {row["name"] for row in client.records}
        assert {"history.memorySources", "turn.recall", "blob.read"} <= names, client.records
        on_gui = [row for row in client.records if row["gui"]]
        assert not on_gui, f"撤回点击仍在 GUI 线程同步做网络 RPC：{on_gui}"
        assert ticks, "撤回点击期间 GUI 事件循环被阻塞（定时器一次都没触发）"
    finally:
        _release(panel)
