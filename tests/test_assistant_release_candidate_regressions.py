# -*- coding: utf-8 -*-
"""4.5 发布候选其余四项的修前回归（真 Qt / 真接线层的产品缝，不连真实 provider）。

覆盖（对应 REVIEW-RELEASE-CANDIDATE-DS-20261214.md）：

* P1-1 带附件排队消息在 Harness 链上派发失败/重复拼附件块，旧引擎也不重复；
* P2-2 后台 A 刷新在飞切 B：A 回音不得画到 B、B 必须重新刷新、动作 taskId 与
  identity 同 owner；
* P2-4 关窗时外来 A 队列草稿损坏/不可写：释放不得静默丢文字，B 草稿正常；
* P3-1 A 提问卡终态后切 B 必须从决策坞摘除，不在 B 残留。

修复前这些用例应为红；负面对照（纯文本队列、同会话刷新、正常草稿、当前会话
提问卡）应保持绿。
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from shiboken6 import isValid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import draft_store, harness_session as session_mod  # noqa: E402
from pet.assistant import turn_journal  # noqa: E402
from pet.assistant.harness_session import session_token  # noqa: E402
from pet.assistant.background_view import (  # noqa: E402
    BackgroundServicesPanel,
)
from pet.chat import question_card as question_mod  # noqa: E402
from pet.chat.question_card import QuestionCard  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from pet.harness_client.client import (  # noqa: E402
    BackgroundControl,
    BackgroundList,
    question_from_notification,
)
from tests import test_assistant_harness_attachments as harness  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_background_view import (  # noqa: E402
    _list_wire,
    _service_wire,
)
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

DISPLAY_BLOCK = "\n\n附件：a.txt"
A_QUEUE_TEXT = "给A的排队消息"
B_DRAFT_TEXT = "B 草稿"


# ---------------------------------------------------------------- 公共 helper
def _two_local_sessions(panel) -> tuple[str, str]:
    """落盘两条本地会话并回到第一条；不跑真实回合。"""
    first = panel.current_session_id()
    assert first and panel.store.save(panel.session)
    panel.new_session()
    _pump_deferred()
    second = panel.current_session_id()
    assert second and second != first and panel.store.save(panel.session)
    panel.store.flush()
    assert panel.select_session(first)
    assert panel.current_session_id() == first
    return first, second


def _old_panel(tmp_path: Path):
    from tests.test_assistant_panel import _panel as panel_factory

    panel, service, cfg = panel_factory(tmp_path)
    cfg.set("assistant_harness_engine", "off")
    assert session_mod.engine_mode(cfg) == session_mod.ENGINE_OFF
    return panel, service, cfg


def _attachment(tmp_path: Path, name: str = "a.txt", body: str = "附件内容") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _files_containing(root: Path, needle: str) -> list[Path]:
    found = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            if needle in path.read_text(encoding="utf-8", errors="ignore"):
                found.append(path)
        except OSError:
            continue
    return found


# ================================================================ P1-1
def test_p1_1_harness_queued_attachment_dispatches_once_without_duplicate_block(tmp_path):
    panel, lane, fake, _workspace = harness._panel(tmp_path)
    try:
        doc = _attachment(tmp_path)
        assert panel.add_attachments([doc])
        panel.set_input_text("看看这个")
        assert panel.queue_message()
        assert panel.queue_count() == 1
        item = panel._turn_queue.items()[0]
        assert item.text == "看看这个"

        assert panel.release_queued(), (
            f"带附件排队消息未派发成功：state={panel.state_text()!r} "
            f"queue={panel.queued_items()!r} held={panel.queue_held()} "
            f"problems={dict(panel._problems)!r}")
        assert len(fake.turns) == 1, (
            f"没有提交到 Harness：queue={panel.queued_items()!r} "
            f"state={panel.state_text()!r}")
        turn = fake.turns[0]
        assert turn.submitted
        context = turn.kwargs["context"]
        structured = context.structured
        assert structured["userText"] == "看看这个"
        assert structured["originalUserText"] == {"version": 1, "text": "看看这个"}
        display = structured["displayText"]
        assert display.count("附件：a.txt") == 1, display
        assert display.count(DISPLAY_BLOCK) == 1, display
        assert display.startswith("看看这个")
        user_bubbles = [bubble for bubble in panel._bubbles if bubble.role == "user"]
        assert len(user_bubbles) == 1, [b.text() for b in user_bubbles]
        assert user_bubbles[0].text().count("附件：a.txt") == 1, user_bubbles[0].text()
        assert panel.queue_count() == 0
    finally:
        harness._release(panel)


def test_p1_1_old_engine_queued_attachment_is_not_duplicated(tmp_path):
    panel, service, _cfg = _old_panel(tmp_path)
    try:
        doc = _attachment(tmp_path)
        assert panel.add_attachments([doc])
        panel.set_input_text("看看这个")
        assert panel.queue_message()
        assert panel.release_queued(), panel.state_text()
        assert len(service.sent) == 1
        assert panel.queue_count() == 0
        messages = service.sent[0][0]
        user_contents = [str(m.get("content") or "") for m in messages
                         if m.get("role") == "user"]
        assert user_contents, messages
        sent_text = user_contents[-1]
        assert "看看这个" in sent_text
        assert sent_text.count("附件：a.txt") == 1, sent_text
        assert sent_text.count(DISPLAY_BLOCK) == 1, sent_text
        user_bubbles = [bubble for bubble in panel._bubbles if bubble.role == "user"]
        assert len(user_bubbles) == 1, [b.text() for b in user_bubbles]
        assert user_bubbles[0].text().count("附件：a.txt") == 1, user_bubbles[0].text()
        persisted = [message.content for message in panel.session.messages
                     if message.role == "user"]
        assert persisted and persisted[-1].count("附件：a.txt") == 1, persisted
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_p1_1_control_plain_queued_message_still_dispatches_once(tmp_path):
    panel, lane, fake, _workspace = harness._panel(tmp_path)
    try:
        panel.set_input_text("纯文字排队")
        assert panel.queue_message()
        assert panel.release_queued(), panel.state_text()
        assert len(fake.turns) == 1
        context = fake.turns[0].kwargs["context"]
        assert context.structured["userText"] == "纯文字排队"
        assert context.structured["originalUserText"] == {
            "version": 1, "text": "纯文字排队"}
        assert panel.queue_count() == 0
    finally:
        harness._release(panel)


# ================================================================ P2-2
class _BackgroundClient:
    """可控后台服务 client：记录身份/动作，用 Event 屏障卡住指定会话的列表读取。"""

    instance_id = "instance:rc-background"
    instance_epoch = 1
    failure = None

    def __init__(self) -> None:
        self.tasks: dict[str, str] = {}
        self.list_calls: list[str] = []
        self.stop_calls: list[tuple[str, str, object]] = []
        self.retain_calls: list[tuple[str, str, object]] = []
        self.block_sid = ""
        self._blocked = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()

    def arm_block(self, session_id: str) -> None:
        with self._lock:
            self.block_sid = str(session_id)
            self._blocked = False
            self.entered.clear()
            self.release.clear()

    def _service(self, session_id: str, task_id: str) -> dict:
        return _service_wire(
            taskId=task_id,
            ownerSessionId=session_id,
            program="rc-bg",
            args=[session_id[-6:]],
            pid=4242,
        )

    def background_list(self, identity, **_kwargs):
        session_id = str(identity.session_id)
        with self._lock:
            self.list_calls.append(session_id)
            should_block = self.block_sid == session_id and not self._blocked
            if should_block:
                self._blocked = True
        if should_block:
            self.entered.set()
            assert self.release.wait(15), "后台列表屏障未被测试放开"
        task_id = self.tasks.get(session_id)
        services = [self._service(session_id, task_id)] if task_id else []
        return BackgroundList.from_wire(_list_wire(*services))

    def list_all_sessions(self, **_kwargs):
        return []

    def subscribe(self, callback):
        return lambda: None

    def call(self, method, _params):
        if method == "history.memorySources":
            return {"kind": "historyMemorySources", "sources": []}
        raise AssertionError(method)

    def background_stop(self, identity, task_id, *, expected_revision=None, **_kwargs):
        session_id = str(identity.session_id)
        with self._lock:
            self.stop_calls.append((session_id, str(task_id), expected_revision))
        return BackgroundControl.from_wire({
            "kind": "backgroundStop",
            "taskId": str(task_id),
            "ownerScope": "session",
            "ownerSessionId": session_id,
            "revision": int(expected_revision or 1) + 1,
            "state": "stopped",
            "duplicate": False,
            "deadlineScope": "session_end",
        })

    def background_retain(self, identity, task_id, *, expected_revision=None, **_kwargs):
        session_id = str(identity.session_id)
        with self._lock:
            self.retain_calls.append((session_id, str(task_id), expected_revision))
        return BackgroundControl.from_wire({
            "kind": "backgroundRetain",
            "taskId": str(task_id),
            "ownerScope": "session",
            "ownerSessionId": session_id,
            "revision": int(expected_revision or 1) + 1,
            "state": "running",
            "duplicate": False,
            "deadlineScope": "session_end",
        })


class _DynamicAssistant:
    """仅提供 lane 需要的身份与 client；不连任何进程。"""

    def __init__(self, workspace, client: _BackgroundClient) -> None:
        self.workspace = str(workspace)
        self._client = client
        self.model_limits: dict = {}

    def client(self):
        return self._client

    def identity(self, session_id):
        return SessionIdentity(
            "profile:local", "backend:local-harness",
            session_token(session_id), session_mod.BRANCH_DEFAULT)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def close(self):
        pass

    def detach_all(self):
        return 0


def _background_panel(tmp_path):
    panel, lane, _fake, workspace = harness._panel(tmp_path)
    client = _BackgroundClient()
    lane._assistant = _DynamicAssistant(workspace, client)
    return panel, lane, client


def _row_task_ids(lane) -> list[str]:
    block = lane._background_panel
    if block is None:
        return []
    return [str(row.task_id()) for row in block.row_widgets()]


def test_p2_2_inflight_a_refresh_does_not_paint_on_b_and_b_refreshes(tmp_path):
    panel, lane, client = _background_panel(tmp_path)
    try:
        local_a, local_b = _two_local_sessions(panel)
        a_token = lane.harness_session_id()
        assert a_token == session_token(local_a)
        b_token = session_token(local_b)
        assert b_token != a_token

        # 等构造/选会话可能排下的后台读取收口，再清空计数开始场景。
        assert wait_for_qt(lambda: not lane._background_busy, budget=3)
        client.list_calls.clear()
        client.tasks[a_token] = "bg-A"
        client.tasks[b_token] = "bg-B"
        client.arm_block(a_token)

        refreshed = []
        bridge = lane._background_hop()
        bridge.refreshed.connect(lambda result, error: refreshed.append((result, error)))

        assert lane.refresh_background_services()
        assert client.entered.wait(10), "A 的 background.list 没有进入屏障"

        # A 的读取还在飞时切到 B：B 的刷新不能被单飞闸永久吞掉。
        assert panel.select_session(local_b)
        assert panel.current_session_id() == local_b
        assert lane.harness_session_id() == b_token

        client.release.set()
        assert wait_for_qt(lambda: any(item[0] is not None for item in refreshed), budget=5)
        assert wait_for_qt(
            lambda: "bg-B" in _row_task_ids(lane)
            and b_token in client.list_calls
            and not lane._background_busy,
            budget=5), (
            f"切到 B 后刷新/上屏不完整：list_calls={client.list_calls!r} "
            f"rows={_row_task_ids(lane)!r}")

        # A 的回音不得画到 B 上；B 自己的服务必须上屏。
        assert "bg-A" not in _row_task_ids(lane), (
            f"A 的回音/旧行残留到了 B：rows={_row_task_ids(lane)!r}")
        block = lane._background_panel
        assert isinstance(block, BackgroundServicesPanel)
        assert "bg-B" in [str(row.task_id()) for row in block.row_widgets()]
        assert block.parent() is panel.activity_dock

        # 在 B 上点动作：taskId 与 identity 必须同属 B。
        row = next(row for row in block.row_widgets() if str(row.task_id()) == "bg-B")
        row.stop_button.click()
        row.stop_button.click()
        assert wait_for_qt(lambda: bool(client.stop_calls), budget=5)
        identity_sid, task_id, _revision = client.stop_calls[-1]
        assert (identity_sid, task_id) == (b_token, "bg-B"), client.stop_calls
    finally:
        client.release.set()
        harness._release(panel)


def test_p2_2_background_action_never_pairs_stale_row_with_current_identity(tmp_path):
    panel, lane, client = _background_panel(tmp_path)
    try:
        local_a, local_b = _two_local_sessions(panel)
        a_token = lane.harness_session_id()
        b_token = session_token(local_b)
        assert wait_for_qt(lambda: not lane._background_busy, budget=3)
        client.list_calls.clear()
        client.tasks[a_token] = "bg-A"
        client.tasks[b_token] = "bg-B"

        # 先在 A 上把 A 的服务行画出来（无屏障）。
        assert lane.refresh_background_services()
        assert wait_for_qt(lambda: "bg-A" in _row_task_ids(lane), budget=5)

        # 切到 B，并把 B 的刷新卡在屏障上：这时如果旧行仍在，动作会带 B 的
        # identity 却用 A 的 taskId。
        client.arm_block(b_token)
        assert panel.select_session(local_b)
        assert client.entered.wait(10), "B 的 background.list 没有进入屏障"
        block = lane._background_panel
        rows = list(block.row_widgets()) if block is not None else []
        stale = next((row for row in rows if str(row.task_id()) == "bg-A"), None)
        if stale is not None:
            stale.stop_button.click()
            stale.stop_button.click()
            assert wait_for_qt(lambda: bool(client.stop_calls), budget=5)
        client.release.set()
        assert wait_for_qt(lambda: not lane._background_busy, budget=5)

        task_owner = {"bg-A": a_token, "bg-B": b_token}
        for identity_sid, task_id, _revision in (*client.stop_calls, *client.retain_calls):
            assert task_owner.get(task_id) == identity_sid, (
                f"动作的 taskId 与 identity 不同 owner："
                f"identity={identity_sid!r} taskId={task_id!r}")
    finally:
        client.release.set()
        harness._release(panel)


def test_p2_2_control_same_session_refresh_and_action_stay_on_owner(tmp_path):
    panel, lane, client = _background_panel(tmp_path)
    try:
        local_a, _local_b = _two_local_sessions(panel)
        a_token = lane.harness_session_id()
        assert wait_for_qt(lambda: not lane._background_busy, budget=3)
        client.list_calls.clear()
        client.tasks[a_token] = "bg-A"

        client.arm_block(a_token)
        assert lane.refresh_background_services()
        assert client.entered.wait(10)
        client.release.set()
        assert wait_for_qt(lambda: "bg-A" in _row_task_ids(lane), budget=5)
        row = next(row for row in lane._background_panel.row_widgets()
                   if str(row.task_id()) == "bg-A")
        row.stop_button.click()
        row.stop_button.click()
        assert wait_for_qt(lambda: bool(client.stop_calls), budget=5)
        identity_sid, task_id, _revision = client.stop_calls[-1]
        assert (identity_sid, task_id) == (a_token, "bg-A")
    finally:
        client.release.set()
        harness._release(panel)


# ================================================================ P2-4
def _queue_foreign_a_message(panel, local_a: str, local_b: str) -> None:
    assert panel.select_session(local_a)
    panel.set_input_text(A_QUEUE_TEXT)
    assert panel.queue_message()
    assert panel.queued_items() == (A_QUEUE_TEXT,)
    assert panel.select_session(local_b)
    assert panel.current_session_id() == local_b
    panel.set_input_text(B_DRAFT_TEXT)


@pytest.mark.parametrize("damage", ["corrupt", "unwritable"])
def test_p2_4_close_does_not_silently_drop_foreign_queue_when_a_draft_fails(
        tmp_path, damage, monkeypatch):
    panel, _service, cfg = _old_panel(tmp_path)
    local_a, local_b = _two_local_sessions(panel)
    _queue_foreign_a_message(panel, local_a, local_b)
    a_store = draft_store.DraftStore(cfg, local_a)
    b_store = draft_store.DraftStore(cfg, local_b)
    if damage == "corrupt":
        a_store.path.parent.mkdir(parents=True, exist_ok=True)
        a_store.path.write_text("{ 不是 json", encoding="utf-8")
    else:
        real_write = turn_journal._supplement_write

        def failing_a_only(path, data):
            if Path(path) == a_store.path:
                return False
            return real_write(path, data)

        monkeypatch.setattr(turn_journal, "_supplement_write", failing_a_only)

    panel.close()
    # 先看内存里是否仍保留可操作副本；再排空 DeferredDelete 看是否被静默释放。
    if isValid(panel):
        alive_with_copy = (
            panel.queue_count() == 1 and A_QUEUE_TEXT in panel.queued_items()
            and not getattr(panel, "_release_committed", False)
            and not getattr(panel, "_release_scheduled", False)
        )
    else:
        alive_with_copy = False
    _pump_deferred()
    alive_after_pump = isValid(panel) and (
        panel.queue_count() == 1 and A_QUEUE_TEXT in panel.queued_items()
        and not getattr(panel, "_release_committed", False)
        and not getattr(panel, "_release_scheduled", False)
    )
    if alive_after_pump:
        # 阻止释放的出口：窗口仍可用，再显示也不丢队列。
        panel.show()
        app.processEvents()
        assert panel.queue_count() == 1
        assert A_QUEUE_TEXT in panel.queued_items()
    else:
        persisted = _files_containing(tmp_path, A_QUEUE_TEXT)
        assert alive_with_copy or persisted, (
            f"关窗释放静默丢掉了外来 A 队列消息（damage={damage}）："
            f"panel_alive={isValid(panel)} persisted={persisted!r} "
            f"a_draft_state={a_store.read().state}")
    # B 的草稿照常保存，且没有把 A 的文字混进 B。
    b_read = b_store.read()
    assert b_read.ok and b_read.draft.text == B_DRAFT_TEXT, b_read
    if damage == "corrupt":
        assert a_store.path.read_text(encoding="utf-8") == "{ 不是 json"
    if isValid(panel):
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("damage", ["corrupt", "unwritable"])
def test_p2_4_repeated_close_and_recovery_release_only_after_draft_writable(
        tmp_path, damage, monkeypatch):
    from pet.chat import lifecycle as lifecycle_mod

    panel, _service, cfg = _old_panel(tmp_path)
    local_a, local_b = _two_local_sessions(panel)
    _queue_foreign_a_message(panel, local_a, local_b)
    a_store = draft_store.DraftStore(cfg, local_a)
    b_store = draft_store.DraftStore(cfg, local_b)
    real_write = turn_journal._supplement_write
    if damage == "corrupt":
        a_store.path.parent.mkdir(parents=True, exist_ok=True)
        a_store.path.write_text("{ 不是 json", encoding="utf-8")
    else:
        def failing_a_only(path, data):
            if Path(path) == a_store.path:
                return False
            return real_write(path, data)

        monkeypatch.setattr(turn_journal, "_supplement_write", failing_a_only)

    releases = []
    real_release_now = lifecycle_mod._release_now

    def observe_release(window, service):
        releases.append(window)
        return real_release_now(window, service)

    monkeypatch.setattr(lifecycle_mod, "_release_now", observe_release)

    panel.show()
    app.processEvents()
    try:
        for _attempt in range(2):
            panel.close()
            app.processEvents()
            _pump_deferred()
            assert isValid(panel) and panel.isVisible(), "失败关窗必须保留可操作面板"
            assert panel.queue_count() == 1
            assert A_QUEUE_TEXT in panel.queued_items()
            assert not panel._release_scheduled
            assert not panel._release_committed
            assert panel.attachment_notice_is_persistent() is True
            assert "其他会话的排队消息无法保存" in panel.attachment_notice_text()
            assert releases == []
            b_read = b_store.read()
            assert b_read.ok and b_read.draft.text == B_DRAFT_TEXT, b_read

        flushed = panel.flush_queue_to_input()
        assert flushed == 0 and flushed.ok is False and flushed.complete is False
        assert [item.text for item in flushed.unwritten] == [A_QUEUE_TEXT]
        assert panel.queue_count() == 1
        assert panel._release() is False
        _pump_deferred()
        assert isValid(panel) and panel.queue_count() == 1
        assert not panel._release_scheduled and not panel._release_committed
        assert releases == []

        if damage == "corrupt":
            a_store.path.unlink()
        else:
            monkeypatch.setattr(turn_journal, "_supplement_write", real_write)

        panel.close()
        _pump_deferred()
        assert not isValid(panel), "草稿恢复可写后关窗应当真正释放"
        assert len(releases) == 1
        a_read = draft_store.DraftStore(cfg, local_a).read()
        assert a_read.ok and a_read.draft.text == A_QUEUE_TEXT, a_read
        b_read = draft_store.DraftStore(cfg, local_b).read()
        assert b_read.ok and b_read.draft.text == B_DRAFT_TEXT, b_read
    finally:
        if isValid(panel):
            panel.deleteLater()
            _pump_deferred()


def test_p2_4_deferred_release_guard_refuses_when_queue_flush_blocked(tmp_path):
    panel, _service, _cfg = _old_panel(tmp_path)
    try:
        panel.hide()
        panel._hidden_while_busy = True
        panel._queue_flush_blocked = True
        panel._release_ctl.maybe_schedule()
        assert panel._deferred_release is True
        panel._release_ctl._commit()
        assert isValid(panel)
        assert not panel._release_scheduled
        assert not panel._release_committed
        assert not panel._deferred_release
        assert not panel._hidden_while_busy
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_p2_4_control_writable_foreign_draft_flushes_and_releases(tmp_path):
    panel, _service, cfg = _old_panel(tmp_path)
    local_a, local_b = _two_local_sessions(panel)
    _queue_foreign_a_message(panel, local_a, local_b)
    panel.close()
    _pump_deferred()
    assert not isValid(panel), "正常草稿路径下关窗应当释放"
    a_read = draft_store.DraftStore(cfg, local_a).read()
    assert a_read.ok and a_read.draft.text == A_QUEUE_TEXT, a_read
    b_read = draft_store.DraftStore(cfg, local_b).read()
    assert b_read.ok and b_read.draft.text == B_DRAFT_TEXT, b_read


# ================================================================ P3-1
def _question_request(lane, *, question_id: str = "question:rc-1", turn_id: str = ""):
    identity = lane.assistant().identity(lane.harness_session_id())
    turn = lane.turn
    turn_id = turn_id or getattr(turn, "harness_turn_id", "") or "turn:rc-1"
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace(
        "+00:00", "Z")
    params = {
        "identity": {
            "profileId": identity.profile_id,
            "backendId": identity.backend_id,
            "instanceId": "instance:rc-question",
            "instanceEpoch": 1,
            "sessionId": identity.session_id,
            "branchId": identity.branch_id,
            "turnId": turn_id,
            "operationId": "operation:rc-1",
        },
        "questionId": question_id,
        "questionRevision": 1,
        "requestId": "request:rc-1",
        "operationId": "operation:rc-1",
        "expiresAt": expires,
        "question": "这一问要保留吗？",
        "options": ["继续", "停"],
        "defaultAnswer": "继续",
        "notificationId": "notification:rc-1",
    }
    request = question_from_notification(params)
    assert request is not None
    return request


def _question_cards_in_dock(panel) -> list:
    return list(panel.decision_dock.holder("harness-question").findChildren(QuestionCard))


def _send_until_active_question(panel, lane):
    panel.set_input_text("先起一轮")
    panel.send_message()
    assert len(lane._assistant.turns) == 1
    assert lane.turn is not None and panel._busy
    request = _question_request(lane)
    lane.on_question(request)
    assert wait_for_qt(lambda: bool(lane._question_cards), budget=3), panel.state_text()
    card = lane._question_cards[request.question_id]
    assert card in _question_cards_in_dock(panel)
    # 用真实按钮收口卡片（跳过/先不回答），再走真实终态收口。
    card._skip.click()
    assert card.status == question_mod.STATUS_CANCELLED
    assert not card.can_answer
    lane.on_terminal(harness._terminal_view(lane))
    assert lane.turn is None and not panel._busy
    assert card in _question_cards_in_dock(panel), "终态后同会话内卡片作为证据仍在"
    return card


@pytest.mark.parametrize("switch", ["select", "new"])
def test_p3_1_terminal_question_card_is_unmounted_when_switching_to_b(
        tmp_path, switch):
    panel, lane, _fake, _workspace = harness._panel(tmp_path)
    try:
        local_a, local_b = _two_local_sessions(panel)
        assert panel.current_session_id() == local_a
        card = _send_until_active_question(panel, lane)

        if switch == "select":
            assert panel.select_session(local_b)
            assert panel.current_session_id() == local_b
        else:
            panel.new_session()
            _pump_deferred()
            assert panel.current_session_id() != local_a

        assert _question_cards_in_dock(panel) == [], (
            f"A 的终态提问卡残留到了 B：{_question_cards_in_dock(panel)!r}")
        assert lane._question_cards == {}, lane._question_cards
        if isValid(card):
            assert card.isHidden()
    finally:
        harness._release(panel)


def test_p3_1_control_active_question_card_stays_in_its_own_session(tmp_path):
    panel, lane, _fake, _workspace = harness._panel(tmp_path)
    try:
        local_a, _local_b = _two_local_sessions(panel)
        assert panel.current_session_id() == local_a
        panel.set_input_text("先起一轮")
        panel.send_message()
        assert lane.turn is not None and panel._busy
        request = _question_request(lane)
        lane.on_question(request)
        assert wait_for_qt(lambda: bool(lane._question_cards), budget=3)
        card = lane._question_cards[request.question_id]
        assert card in _question_cards_in_dock(panel)
        assert not card.isHidden()
        assert card.can_answer
    finally:
        harness._release(panel)
