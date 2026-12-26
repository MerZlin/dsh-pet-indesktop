# -*- coding: utf-8 -*-
"""关窗重开后的恢复体感：新开面板自动打开最近会话并恢复正文。

回归的是公开行为：新面板构造/侧栏刷新后没有明确活动会话时，最近一条可见会话被
选中且正文（用户消息、回答、工具步骤）回到屏上；显式「新对话」、草稿与待处理
身份不被覆盖。
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session_rail_refresh  # noqa: E402
from pet.assistant.harness_sessions import TranscriptPage, TranscriptTurn  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

PROFILE = "profile:auto-restore"
BACKEND = "backend:auto-restore"
BRANCH = session_mod.BRANCH_DEFAULT
NEWEST = "session:newest"
OLDER = "session:older"


@pytest.fixture(autouse=True)
def _no_real_harness_binary(monkeypatch, tmp_path):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-pet-harness.exe"))


class _Client:
    instance_id = "instance:auto-restore"
    instance_epoch = 1
    failure = None

    def __init__(self, rows):
        self.rows = list(rows)

    def subscribe(self, _callback):
        return lambda: None

    def projection(self, _identity):
        return SimpleNamespace(events=(), history_revision=(0, -1))

    def list_all_sessions(self, **_kwargs):
        return [
            SimpleNamespace(session_id=session_id, updated_at=updated_at,
                            event_count=1, terminal_state="completed", branch_id="")
            for session_id, updated_at in self.rows
        ]


class _Assistant:
    def __init__(self, rows, workspace):
        self._client = _Client(rows)
        self.workspace = str(workspace)
        self.root = str(workspace)

    def client(self):
        return self._client

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def identity(self, session_id, branch_id=None):
        token = session_mod.session_token(session_id)
        return SessionIdentity(PROFILE, BACKEND, token, branch_id or BRANCH)

    def close(self):
        pass


def _fake_open_transcript(assistant, session_id, **_kwargs):
    identity = assistant.identity(session_id)
    turn = TranscriptTurn(
        turn_id="turn:restored",
        user_text="把报告整理一下",
        assistant_text="报告已经整理好了。",
        tools=(("fs_write", "written", "report.md"),),
        terminal_state="completed",
    )
    return TranscriptPage(
        events=(), turns=(turn,), view=None, high_watermark=0,
        client=assistant._client, identity=identity, history_revision=(0, -1),
    )


def _config(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_memory_enabled", False)
    config.set("assistant_harness_verify", "off")
    assert config.save() is True
    return config, workspace


def _install_harness(monkeypatch, rows, workspace):
    assistant = _Assistant(rows, workspace)
    monkeypatch.setattr(
        lane_mod.HarnessLane, "assistant", lambda _self: assistant, raising=True)
    monkeypatch.setattr(sessions_mod, "open_transcript", _fake_open_transcript)
    return assistant


def _make_panel(tmp_path, monkeypatch, rows):
    config, workspace = _config(tmp_path)
    assistant = _install_harness(monkeypatch, rows, workspace)
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    return panel, config, assistant


def _release(panel):
    if panel is None:
        return
    try:
        lane_mod.close_lane(panel)
    except Exception:  # noqa: BLE001
        pass
    panel.deleteLater()
    _pump_deferred()


def _bubble_texts(panel):
    return [bubble.text() for bubble in panel._bubbles]


def _selected_row_id(panel):
    item = panel.session_list.currentItem()
    return "" if item is None else str(item.data(Qt.ItemDataRole.UserRole) or "")


def test_new_panel_auto_restores_the_most_recent_session(tmp_path, monkeypatch):
    rows = [
        (NEWEST, "2026-12-15T10:00:00+00:00"),
        (OLDER, "2026-12-14T10:00:00+00:00"),
    ]
    panel, _config, _assistant = _make_panel(tmp_path, monkeypatch, rows)
    try:
        texts = _bubble_texts(panel)
        assert "把报告整理一下" in texts, f"最近会话的用户消息没有恢复：{texts}"
        assert any("报告已经整理好了。" in text for text in texts), texts
        assert any("fs_write" in text or "report.md" in text
                   for text in texts + [panel._bubbles[-1].steps_text()]), (
            "最近会话的工具步骤没有恢复")
        assert not panel.empty_state_visible(), "有最近会话时不许停在空态"
        assert _selected_row_id(panel) == NEWEST, (
            f"侧栏没有选中最近会话：{_selected_row_id(panel)!r}")
    finally:
        _release(panel)


def test_async_rail_publish_auto_restores_the_most_recent_session(tmp_path, monkeypatch):
    panel, _config, assistant = _make_panel(tmp_path, monkeypatch, [])
    try:
        assert panel.empty_state_visible()
        assistant._client.rows = [
            (OLDER, "2026-12-14T10:00:00+00:00"),
            (NEWEST, "2026-12-15T10:00:00+00:00"),
        ]
        session_rail_refresh.refresh_async(panel)
        assert wait_for_qt(lambda: "把报告整理一下" in _bubble_texts(panel), 5), (
            _bubble_texts(panel))
        assert _selected_row_id(panel) == NEWEST
        assert not panel.empty_state_visible()
    finally:
        _release(panel)


def test_explicit_new_session_is_not_overwritten_by_rail_refresh(tmp_path, monkeypatch):
    panel, _config, assistant = _make_panel(tmp_path, monkeypatch, [])
    try:
        panel.new_session()
        new_id = panel.current_session_id()
        assistant._client.rows = [(NEWEST, "2026-12-15T10:00:00+00:00")]
        panel.refresh_sessions()
        app.processEvents()
        assert panel.current_session_id() == new_id
        assert panel.empty_state_visible()
        assert _bubble_texts(panel) == []
        assert _selected_row_id(panel) != NEWEST
    finally:
        _release(panel)


def test_a_draft_in_progress_is_not_overwritten_by_restore(tmp_path, monkeypatch):
    panel, _config, assistant = _make_panel(tmp_path, monkeypatch, [])
    try:
        panel.set_input_text("还没发出去的草稿")
        current = panel.current_session_id()
        assistant._client.rows = [(NEWEST, "2026-12-15T10:00:00+00:00")]
        panel.refresh_sessions()
        app.processEvents()
        assert panel.current_session_id() == current
        assert panel.input_text() == "还没发出去的草稿"
        assert panel.empty_state_visible()
        assert _bubble_texts(panel) == []
    finally:
        _release(panel)


def test_pending_or_bound_identity_is_not_overwritten_by_restore(tmp_path, monkeypatch):
    panel, _config, assistant = _make_panel(tmp_path, monkeypatch, [])
    try:
        current = panel.current_session_id()
        identity = SessionIdentity(
            PROFILE, BACKEND, session_mod.session_token(current), BRANCH)
        panel._pending_submissions = {identity: "submission:pending"}
        assistant._client.rows = [(NEWEST, "2026-12-15T10:00:00+00:00")]
        panel.refresh_sessions()
        app.processEvents()
        assert panel.current_session_id() == current
        assert panel.empty_state_visible()
        assert _bubble_texts(panel) == []

        panel._pending_submissions = {}
        lane = panel._harness_lane
        lane.session_id = current
        lane._bound_panel_session_id = current
        panel.refresh_sessions()
        app.processEvents()
        assert panel.current_session_id() == current
        assert panel.empty_state_visible()
        assert _bubble_texts(panel) == []
        assert _selected_row_id(panel) != NEWEST
    finally:
        _release(panel)
