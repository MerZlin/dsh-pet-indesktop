# -*- coding: utf-8 -*-
"""新斜杠命令的面板/UI 接线：真实行为、禁用与零模型。"""
from __future__ import annotations

import os
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import ai_settings_entry  # noqa: E402
from pet.assistant import command_center as center_mod  # noqa: E402
from pet.assistant import commands as commands_mod  # noqa: E402
from pet.assistant import goal_conversation, goal_conversation_card  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall  # noqa: E402
from pet.assistant import model_switcher  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client.errors import HarnessRpcError  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


def _run(panel, text: str) -> str:
    panel.set_input_text(text)
    panel.send_message()
    _pump_deferred()
    return panel.state_text()


def _palette_rows(panel) -> dict:
    panel.set_input_text("/")
    _pump_deferred()
    return {row.candidate().name: row for row in panel.slash_palette().row_widgets()}


# ---------------------------------------------------------------- export/locale


def test_locale_is_local_and_never_writes_config_or_calls_model(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        before = repr(cfg.data)
        said = _run(panel, "/locale")
        assert "zh-CN" in said and "仅支持" in said
        assert service.sent == []

        said = _run(panel, "/locale   zh-CN")
        assert "zh-CN" in said and "已是当前有效语言" in said
        assert panel._command_center.history.entries()[-1] == "/locale   zh-CN"

        said = _run(panel, "/locale en-US")
        assert "不支持" in said and "zh-CN" in said
        assert service.sent == []
        assert repr(cfg.data) == before, "locale 不许写任何虚假的语言配置"
        assert panel.input_text() == ""
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_expert_and_workflow_are_disabled_in_palette_help_and_handler(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        rows = _palette_rows(panel)
        for name in ("expert", "workflow"):
            row = rows[name]
            assert row.property("unavailable") is True
            assert row.candidate().disabled == commands_mod.RUNTIME_DISABLED_REASON
            assert commands_mod.RUNTIME_DISABLED_REASON in row.summary_label.text()

        said = _run(panel, "/help")
        reply = panel._bubbles[-1].text()
        assert "/expert" in reply and "/workflow" in reply
        assert commands_mod.RUNTIME_DISABLED_REASON in reply
        assert service.sent == []

        for text in ("/expert", "/workflow"):
            said = _run(panel, text)
            assert said == commands_mod.RUNTIME_DISABLED_REASON
        assert service.sent == []
        assert "运行时未启用" in panel._command_expert(None)
        assert "运行时未启用" in panel._command_workflow(None)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- effort


def test_effort_lists_switches_through_model_switcher_and_rejects_bad_level(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    calls = []
    real_switch = model_switcher.switch_reasoning_effort

    def recording_switch(target, level, *, actions=()):
        calls.append(level)
        return real_switch(target, level, actions=actions)

    monkeypatch.setattr(model_switcher, "switch_reasoning_effort", recording_switch)
    try:
        panel.settings.active_config.model = "gpt-6.2-sol"
        cfg.set_chat_settings(panel.settings)
        cfg.save()
        before = cfg.get("chat_reasoning_effort", "")

        said = _run(panel, "/effort")
        assert "gpt-6.2-sol" in said and "当前思考档位" in said
        assert "low" in said and "high" in said and "max" in said
        assert calls == []

        said = _run(panel, "/effort low")
        assert "已设为「低」" in said and "下一轮生效" in said
        assert calls == ["low"]
        assert cfg.get("chat_reasoning_effort") == "low"
        assert Config(base=tmp_path).get("chat_reasoning_effort") == "low"

        said = _run(panel, "/variant xhigh")
        assert "已设为「超高」" in said
        assert calls == ["low", "xhigh"]
        assert cfg.get("chat_reasoning_effort") == "xhigh"

        said = _run(panel, "/effort bogus")
        assert "不支持这个思考档位" in said and "配置未改动" in said
        assert calls == ["low", "xhigh"], "非法档位不许调用切换核心"
        assert cfg.get("chat_reasoning_effort") == "xhigh"
        assert service.sent == []
        assert panel._command_center.history.entries()[-1] == "/effort bogus"
        assert before != cfg.get("chat_reasoning_effort")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- mode


def test_mode_uses_the_same_mode_chip_implementation_without_a_new_table(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", session_mod.ENGINE_OFF)
    cfg.save()
    calls = []
    real_choose = panel.choose_mode

    def recording_choose(mode, *, confirmed=False):
        calls.append((mode, confirmed))
        return real_choose(mode, confirmed=confirmed)

    monkeypatch.setattr(panel, "choose_mode", recording_choose)
    try:
        said = _run(panel, "/mode")
        assert "当前运行模式" in said and "工作区内" in said
        for token in ("plan", "build", "edit", "yolo"):
            assert token in said
        assert calls == []

        said = _run(panel, "/mode plan")
        assert calls == [("read-only", True)]
        assert "已改为「只读」" in said
        assert panel.current_mode() == "read-only"
        assert cfg.get("chat_agent_tools") is False
        assert cfg.get("chat_agent_exec") is False

        said = _run(panel, "/mode yolo")
        assert calls[-1] == ("host-auto", True)
        assert "完全开放" in said
        assert panel.current_mode() == "host-auto"
        assert cfg.get("chat_agent_tools") is True
        assert cfg.get("chat_agent_exec") is True
        assert cfg.get("chat_agent_write_trust_mode") == "always"

        said = _run(panel, "/mode edit")
        assert calls[-1] == ("workspace", True)
        assert panel.current_mode() == "workspace"
        assert "工作区内" in said

        before_calls = list(calls)
        said = _run(panel, "/mode bogus")
        assert "不支持这个运行模式" in said
        assert calls == before_calls
        assert panel.current_mode() == "workspace"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- resume


def _save_session(panel, tmp_path, title: str, workspace: Path) -> str:
    session = session_view.new_session(panel.config, workspace=str(workspace))
    session.custom_title = title
    session.messages.append(ChatMessage("user", f"{title} 的内容"))
    assert panel.store.save(session)
    panel.store.flush()
    return session.session_id


def test_resume_restores_recent_current_workspace_or_exact_and_fails_honestly(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        workspace = tmp_path / "ws"
        other = tmp_path / "ws-other"
        workspace.mkdir()
        other.mkdir()
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.save()
        first = _save_session(panel, tmp_path, "较早同区", workspace)
        time.sleep(0.02)
        second = _save_session(panel, tmp_path, "同区当前", workspace)
        time.sleep(0.02)
        different = _save_session(panel, tmp_path, "别区最新", other)
        panel.refresh_sessions()
        assert panel.select_session(second) is True
        assert panel.current_session_id() == second

        said = _run(panel, "/resume")
        assert "已恢复会话" in said and "较早同区" in said
        assert panel.current_session_id() == first, "无参恢复必须选当前工作区最近一条，不选别区"
        assert panel.current_session_id() != different

        assert panel.select_session(second) is True
        said = _run(panel, f"/resume {first}")
        assert "已恢复会话" in said
        assert panel.current_session_id() == first

        assert panel.select_session(second) is True
        said = _run(panel, "/resume definitely-missing")
        assert "找不到或打不开会话" in said
        assert panel.current_session_id() == second, "失败不许新建会话冒充"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_resume_is_unavailable_while_busy_and_reports_the_same_reason(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        before = panel.current_session_id()
        panel._busy = True
        outcome = panel.command_registry().invoke(
            panel.command_registry().parse("/resume"), state=panel._command_state())
        assert outcome.status == commands_mod.STATUS_UNAVAILABLE
        assert outcome.message == commands_mod.BUSY_RESUME_REASON_COPY
        said = _run(panel, "/resume")
        assert said == commands_mod.BUSY_RESUME_REASON_COPY
        assert panel.current_session_id() == before
        assert service.sent == []
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- compact


class _CompactLane:
    def __init__(self, assistant):
        self._assistant = assistant

    def assistant(self):
        return self._assistant

    def composer_owner(self):
        from pet.assistant.turn_queue import ComposerOwner

        return ComposerOwner("sess-ui", "branch:main")

    def harness_session_id(self):
        return "session:ui"

    def plan_items(self):
        return ()

    def plan_revision(self):
        return None


class _CompactAssistant:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def compact_session(self, session_id, *, branch_id="", timeout=None):
        self.calls.append((session_id, branch_id))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize("result,expected", [
    (SimpleNamespace(status="completed", summary_source="model", sequence=3, detail=""),
     "已压缩当前会话"),
    (SimpleNamespace(status="empty", summary_source="", sequence=None,
                     detail="there is no legal earlier boundary to compact yet"),
     "没有可压缩的内容"),
    (SimpleNamespace(status="alreadyRunning", summary_source="", sequence=None, detail=""),
     "已经在压缩中"),
    (SimpleNamespace(status="cancelled", summary_source="", sequence=None, detail=""),
     "已取消"),
])
def test_compact_runs_off_gui_handles_every_status_and_never_calls_model(
        tmp_path, result, expected):
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    cfg.save()
    assistant = _CompactAssistant(result=result)
    panel._harness_lane = _CompactLane(assistant)
    try:
        panel.set_input_text("/compact")
        panel.send_message()
        assert panel.state_text() == center_mod.COMPACT_PENDING_TEXT
        _pump_deferred()
        assert _pump_until(lambda: expected in panel.state_text(), 5), panel.state_text()
        assert assistant.calls == [("sess-ui", "branch:main")]
        assert service.sent == []
        assert panel._command_center.history.entries()[-1] == "/compact"
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_compact_busy_error_and_busy_state_do_not_queue(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    cfg.save()
    assistant = _CompactAssistant(error=HarnessRpcError(
        -32002, "protocol_violation", "branch busy", {"runningTurnId": "turn:x"}))
    panel._harness_lane = _CompactLane(assistant)
    try:
        _run(panel, "/compact")
        assert _pump_until(lambda: "没有排队" in panel.state_text(), 5), panel.state_text()
        assert assistant.calls == [("sess-ui", "branch:main")]

        assistant.calls.clear()
        panel._busy = True
        outcome = panel.command_registry().invoke(
            panel.command_registry().parse("/compact"), state=panel._command_state())
        assert outcome.status == commands_mod.STATUS_UNAVAILABLE
        assert outcome.message == commands_mod.BUSY_COMPACT_REASON_COPY
        said = _run(panel, "/compact")
        assert said == commands_mod.BUSY_COMPACT_REASON_COPY
        assert assistant.calls == [], "主回合运行时 /compact 不能排队或发 RPC"
        assert service.sent == []
    finally:
        panel._busy = False
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- fork / rewind


def test_fork_latest_uses_branch_recall_and_refuses_checkpoint_ids(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    cfg.set("assistant_harness_engine", session_mod.ENGINE_PIPE)
    cfg.save()
    intent = SimpleNamespace(turn_id="turn:9", event_id="event:9")
    panel._harness_lane = SimpleNamespace(
        recall_intents=lambda: (intent,),
        harness_session_id=lambda: "session:abc",
    )
    calls = []

    def fake_recall(panel_arg, **kwargs):
        calls.append((panel_arg, kwargs))
        return message_recall.RecallOutcome(
            message_recall.STATUS_OK, turn_id="turn:9", branch_id="branch:new")

    monkeypatch.setattr(message_recall, "recall_message", fake_recall)
    try:
        said = _run(panel, "/fork latest")
        assert "分支召回" in said and "不是工作区 checkpoint" in said
        assert calls and calls[0][0] is panel
        assert calls[0][1]["turn_id"] == "turn:9"
        assert calls[0][1]["anchor_event_id"] == "event:9"
        assert calls[0][1]["session_id"] == "session:abc"
        assert calls[0][1]["bound_intent"] is intent
        assert panel._command_center.history.entries()[-1] == "/fork latest"

        calls.clear()
        said = _run(panel, "/fork checkpoint_abc")
        assert "没有工作区 checkpoint" in said and "checkpoint id" in said
        assert "不可用" in said
        assert calls == []
        assert service.sent == []
    finally:
        panel._harness_lane = None
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_rewind_reads_latest_record_without_restoring_and_refuses_checkpoint_ids(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    restored = []
    changes_calls = []
    sink = SimpleNamespace(
        changes=lambda: changes_calls.append(1) or (
            SimpleNamespace(path="笔记.txt", restorable=True, reason=""),),
        restore=lambda: restored.append(1),
    )
    panel._undo_target_turn = lambda: "turn:1"
    panel._rewind_for = lambda turn_id: sink
    try:
        said = _run(panel, "/rewind")
        assert "没有工作区 checkpoint" in said and "笔记.txt" in said
        assert "只读查看" in said and "/undo" in said
        assert restored == [] and service.sent == []

        said = _run(panel, "/rewind latest")
        assert "只读查看" in said and restored == []

        before = len(changes_calls)
        said = _run(panel, "/rewind checkpoint_xyz")
        assert "没有工作区 checkpoint" in said and "checkpoint id" in said
        assert "不可用" in said
        assert len(changes_calls) == before
        assert restored == []
        assert service.sent == []
        assert "撤回了" not in panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- goal


class _GoalConnection:
    def __init__(self):
        self.calls = []
        self.goals = [{
            "goalId": "goal:one",
            "objective": "写季度报告",
            "status": "active",
            "storedRevision": 2,
            "nextAction": "continue",
            "acceptance": {"criteria": [
                {"id": "manual:1", "kind": "manual", "statement": "核对数字"},
            ]},
        }]

    def call(self, method, params=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "goal.list":
            return {"kind": "goal.list", "goals": deepcopy(self.goals)}
        if method in ("goal.pause", "goal.resume"):
            goal = next(item for item in self.goals if item["goalId"] == params["goalId"])
            assert params["expectedRevision"] == goal["storedRevision"]
            goal["status"] = "paused" if method == "goal.pause" else "active"
            goal["storedRevision"] += 1
            return {"kind": method, "accepted": True}
        if method == "goal.create":
            self.goals.append({
                "goalId": "goal:new",
                "objective": params["objective"],
                "status": "active",
                "storedRevision": 1,
                "acceptance": params["acceptance"],
            })
            return {"kind": "goal.create", "accepted": True}
        raise AssertionError(method)


def test_goal_command_goes_through_goal_service_and_refreshes_projection(
        tmp_path, monkeypatch):
    panel, service, _cfg = _panel(tmp_path)
    connection = _GoalConnection()
    refreshed = []
    monkeypatch.setattr(goal_conversation_card, "goal_connection",
                        lambda owner: connection)
    monkeypatch.setattr(goal_conversation, "_goal_attest_identity",
                        lambda owner, link: None)
    monkeypatch.setattr(panel, "goal_conversation_card",
                        SimpleNamespace(refresh=lambda: refreshed.append(1)))
    try:
        said = _run(panel, "/goal")
        assert "写季度报告" in said
        assert [name for name, _ in connection.calls] == ["goal.list"]
        assert service.sent == []

        connection.calls.clear()
        said = _run(panel, "/goal pause")
        assert "已暂停目标" in said
        assert "goal.pause" in [name for name, _ in connection.calls]
        assert refreshed

        connection.calls.clear()
        said = _run(panel, "/goal resume")
        assert "已恢复目标" in said
        assert "goal.resume" in [name for name, _ in connection.calls]

        connection.calls.clear()
        said = _run(panel, "/goal clear")
        assert "已暂停目标" in said and "没有对应接口" in said and "不支持" in said
        assert "goal.pause" in [name for name, _ in connection.calls]

        connection.calls.clear()
        said = _run(panel, "/goal replace 新目标")
        assert "已替换目标" in said and "新目标" in said
        create = [params for name, params in connection.calls if name == "goal.create"]
        assert create and create[0]["objective"] == "新目标"
        assert service.sent == [], "/goal 全程不进模型"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
