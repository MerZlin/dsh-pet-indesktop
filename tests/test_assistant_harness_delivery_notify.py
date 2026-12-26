from __future__ import annotations

import logging
import sys
import threading
import traceback

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from shiboken6 import isValid

from pet.services.app_exit import _close_assistant

from pet import quiet_mode
from pet.assistant import harness_lane, harness_session, jobs, notify, terminal_report
from tests.test_assistant_delivery_notify import _arm, _calls
from tests.test_assistant_harness_panel import _pump
from tests.test_assistant_panel import _pump_deferred
from tests.test_harness_client_support import (
    assert_scripted, harness_binary, isolated, serve_process, write_script,
)

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")


@pytest.mark.parametrize(("window", "quiet", "broken", "expected"), [
    ("hidden", False, False, 1), ("visible", False, False, 0), ("hidden", True, False, 0),
    ("minimized", False, False, 1), ("hidden", False, True, 1),
], ids=["hidden", "visible", "quiet", "minimized", "notifier-error"])
def test_harness_terminal_notifies_only_in_the_background(tmp_path, monkeypatch, caplog,
                                                         window, quiet, broken, expected):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        script = write_script(tmp_path, [{"text": "这是真回合的答复。", "finishReason": "stop"}])
        panel, service, config, instance = _arm(tmp_path / "config-root")
        config.set("assistant_harness_engine", harness_session.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("assistant_harness_verify", "off")
        config.set("chat_agent_write_root", str(workspace))
        config.set("system_notifications_enabled", True)
        assert config.save()
        if broken:
            notifier = panel._system_notifier

            def broken_notifier(*args, **kwargs):
                notifier(*args, **kwargs)
                raise OSError("notification backend unavailable")

            monkeypatch.setattr(panel, "_system_notifier", broken_notifier)
        quiet_state = quiet_mode.QuietState()
        monkeypatch.setattr(quiet_mode, "_SHARED_STATE", quiet_state)
        if quiet:
            quiet_state.start()
        assert quiet_state.manual_active() == quiet

        submitted_callbacks = []
        submit_turn = harness_session.HarnessAssistant.submit_turn

        def observe_submission(assistant, *args, **kwargs):
            submitted_callbacks.append(kwargs["on_terminal"])
            return submit_turn(assistant, *args, **kwargs)

        monkeypatch.setattr(harness_session.HarnessAssistant, "submit_turn", observe_submission)
        try:
            panel.show()
            panel.set_input_text("只需要回复一句话")
            panel.send_message()
            lane = harness_lane.lane_for(panel)
            assert lane is not None and lane.turn is not None
            turn = lane.turn
            if window == "hidden":
                panel.hide()
            elif window == "minimized":
                panel.showMinimized()
            assert panel.isHidden() == (window == "hidden")
            assert panel.isMinimized() == (window == "minimized")
            assert _pump(lambda: lane.turn is None and lane.last_view.is_terminal)
            assert service.sent == []
            first = lane.last_view
            assert first.body == "这是真回合的答复。"
            assert first.terminal_state == "delivered_unverified"
            assert first.turn_id == turn.harness_turn_id
            process, argv, _ = serve_process(turn.identity.profile_id)
            assert_scripted({process.pid: argv})
            assert [job.status for job in panel.job_registry().jobs(panel.current_session_id())] == [
                jobs.STATUS_DELIVERED_UNVERIFIED,
            ]
            calls = _calls(instance)
            print(f"{window=} {quiet=} notifier={len(calls)}")
            assert len(calls) == expected
            assert ("notification backend unavailable" in caplog.text) == broken
            if not calls:
                return
            assert len(submitted_callbacks) == 1
            notice = calls[0]
            print(f"body={notice['message']}")
            # 通知正文 = 终态那一句 + 「点一下回到那一轮看现场」这个动作。动作属于通知本身，
            # 不属于哪一句措辞：修前具体结论把整句覆盖掉，用户收到通知却不知道能点回去。
            assert notice["message"] == (
                terminal_report.delivered_unverified_state().rstrip("。") + notify._TAIL)

            receipts = []

            def relay_terminal(view):
                receipts.append(view)
                submitted_callbacks[0](view)

            with_replay = lane.assistant().attach_turn(first.session_id, cursor_sequence=0,
                                                       on_terminal=relay_terminal)
            try:
                with_replay.start()
                assert _pump(lambda: receipts and lane.last_view is receipts[-1])
                assert [view.turn_id for view in receipts] == [first.turn_id]
                print(f"reattach terminal={receipts[0].turn_id} notifier={len(calls)}")
                assert len(calls) == 1
            finally:
                with_replay.close()

            panel.new_session()
            assert lane.harness_session_id() != first.session_id
            with caplog.at_level(logging.INFO, logger="pet.assistant.entry"):
                notice["on_click"]()
            assert panel.isVisible() and not panel.isMinimized()
            assert lane.harness_session_id() == first.session_id
            assert any(bubble.text() == first.body for bubble in panel._bubbles)
            assert "点通知后会话没有切换" not in caplog.text
        finally:
            harness_lane.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()


@pytest.mark.parametrize("managed_close", [False, True], ids=["direct-destroy", "app-exit"])
def test_late_harness_terminal_after_destruction(tmp_path, monkeypatch, caplog, managed_close):
    arrived, allow_delivery, queued = threading.Event(), threading.Event(), threading.Event()
    if managed_close:
        allow_delivery.set()
    original_submit = harness_session.HarnessAssistant.submit_turn
    original_terminal = harness_lane.HarnessLane.on_terminal
    receipts = []
    dispatched = []
    exceptions = []

    def observe_dispatch(lane, view):
        dispatched.append(view)
        return original_terminal(lane, view)

    monkeypatch.setattr(harness_lane.HarnessLane, "on_terminal", observe_dispatch)

    def record_exception(*info):
        exceptions.append("".join(traceback.format_exception(*info)))
        sys.__excepthook__(*info)

    def observe_submission(assistant, *args, **kwargs):
        deliver = kwargs["on_terminal"]

        def record_terminal(view):
            receipts.append(view)
            arrived.set()
            if allow_delivery.wait(30):
                deliver(view)
                queued.set()

        kwargs["on_terminal"] = record_terminal
        return original_submit(assistant, *args, **kwargs)

    monkeypatch.setattr(sys, "excepthook", record_exception)
    monkeypatch.setattr(harness_session.HarnessAssistant, "submit_turn", observe_submission)
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        script = write_script(tmp_path, [{"text": "退出前的真实答复", "finishReason": "stop"}])
        panel, service, config, instance = _arm(tmp_path / "config-root")
        config.set("assistant_harness_engine", harness_session.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("assistant_harness_verify", "off")
        config.set("chat_agent_write_root", str(workspace))
        config.set("system_notifications_enabled", True)
        assert config.save()
        try:
            panel.show()
            panel.set_input_text("只回复一句话")
            panel.send_message()
            lane = harness_lane.lane_for(panel)
            assert lane is not None and lane.turn is not None
            turn = lane.turn
            assistant = lane.assistant()
            process, argv, _ = serve_process(turn.identity.profile_id)
            assert_scripted({process.pid: argv})
            assert arrived.wait(30), "未从真实 Harness 收到终态"
            assert lane.turn is turn and lane.last_view is None
            assert [(view.turn_id, view.body) for view in receipts] == [
                (turn.harness_turn_id, "退出前的真实答复"),
            ]
            if managed_close:
                assert queued.wait(30), "关闭前必须已经排队"
                _close_assistant(panel)
                assert panel._release_scheduled
            else:
                panel.deleteLater()
            QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
            assert not isValid(panel), "必须先真正销毁 QWidget，再处理已排队的终态"
            assert queued.is_set() == managed_close
            allow_delivery.set()
            assert queued.wait(30), "销毁后终态仍须经过真实 Qt 信号"
            print(f"{managed_close=} turn={turn.harness_turn_id} destroyed=True before Qt delivery")
            assert _pump(lambda: bool(dispatched), 30), "已排队的终态必须到达原回调"
            assert dispatched == receipts
            assert not exceptions, "".join(exceptions)
            assert "already deleted" not in caplog.text
            assert _calls(instance) == [] and service.sent == []
            print(f"{managed_close=} notices=0 exceptions=0")
        finally:
            allow_delivery.set()
            if isValid(panel):
                harness_lane.close_lane(panel)
                panel.deleteLater()
                QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
            elif not managed_close:
                turn.close()
                assistant.close()
