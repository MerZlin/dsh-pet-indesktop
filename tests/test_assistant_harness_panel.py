# -*- coding: utf-8 -*-
"""R2-Wiring × 面板：助手回合真的走 Harness（Qt offscreen，真机 stdio）。

盯的是"接线"而不是"投影"：

1. `assistant_harness_engine` 打开后，一条普通的助手回合**真的**提交进 Harness，
   并且**不再**调用注入的 `ChatService`（进程内 provider 一个字节都没跑）；
2. 气泡上的正文、任务中心里的状态都来自同一份投影；终态那一份 `note` 为空；
3. `/stop` 这类界面动词仍然归面板（引擎选择不许把它们吞掉）；
4. 停机路径把回合与客户端一起收口，不留"运行中"的 job。

隔离：数据根与 Harness store 都在 tmp 下，脚本 provider，无真实模型调用。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)


def _pump(condition, budget: float = 120.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _config(base: Path, *, workspace: Path, script: Path) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    # 这一轮"怎么算做成"的唯一来源：一条真会跑的命令（文件读得出来 = 写成功了）。
    config.set("assistant_harness_verify", json.dumps(
        ["cmd", "/c", "type", str(workspace / "panel.txt").replace("/", "\\")]))
    assert config.save() is True
    return config


def test_the_panel_submits_the_turn_through_the_harness_lane(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "panel.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "panel truth"}}],
             "finishReason": "tool_use"},
            {"text": "panel wrote the note", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            assert lane_mod.engine_mode(config) == session_mod.ENGINE_STDIO
            panel.set_input_text("write the panel note")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None and lane.turn is not None, "这一轮必须在 Harness 上跑"
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
            job = panel.job_registry().jobs(panel.current_session_id())
            text = panel._bubbles[-1].text() if panel._bubbles else ""
            assert lane.turn is None, "终态之后不许还挂着一个在途回合"
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()

    # 进程内 provider 一次都没被用到：提交真的落在 Harness 上。
    assert service.sent == [], "Harness 引擎开着时不许再走 ChatService"
    assert target.read_text(encoding="utf-8") == "panel truth"
    assert "panel wrote the note" in text, text
    assert job and job[0].status == jobs_mod.STATUS_DONE
    assert job[0].note == "", "终态记录不许还挂着活动行"


def test_a_slash_command_still_belongs_to_the_panel_and_never_reaches_the_harness(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "unused", "finishReason": "stop"}])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            panel.set_input_text("/stop")
            panel.send_message()
            app.processEvents()
            lane = lane_mod.lane_for(panel)
            assert lane is not None and lane.turn is None, "/stop 不是一次提交"
            assert service.sent == []
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()


def test_the_harness_lane_speaks_the_same_mirror_vocabulary():
    """Harness 回合的桌宠状态名与面板/内核那一套逐字相同（第二套词会被静默拒收）。"""
    from pet.agent_link.assistant_mirror import MIRROR_STATES

    for name in (lane_mod.MIRROR_WORKING, lane_mod.MIRROR_DONE,
                 lane_mod.MIRROR_FAILED, lane_mod.MIRROR_STOPPED):
        assert name in MIRROR_STATES, f"{name!r} 不在镜像内核的 MIRROR_STATES 里"
    assert lane_mod.MIRROR_WORKING == asst_panel._MIRROR_WORKING
    assert lane_mod.MIRROR_DONE == asst_panel._MIRROR_DONE
    assert lane_mod.MIRROR_FAILED == asst_panel._MIRROR_FAILED
    assert lane_mod.MIRROR_STOPPED == asst_panel._MIRROR_STOPPED


def test_the_reasoning_preference_survives_the_turn(tmp_path):
    """思考默认收起；用户亲手展开过之后，偏好记进配置、下一轮仍按那一档重建投影。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "想一想就好", "finishReason": "stop"}])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        # 显式 off：这一轮**有意**没有独立验证 ⇒ 不会被判完成（缺省是产物档，见 R3）。
        config.set("assistant_harness_verify", "off")
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            assert session_mod.reasoning_preference(config) is False, "默认收起"
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            turn = lane.assistant().submit_turn(
                "想一想就好", session_id=panel.current_session_id(),
                turn_id="turn-preference", nonce="preference-1")
            assert turn.view_projection.reasoning_expanded is False
            turn.set_reasoning_expanded(True)
            bubble = panel._add_bubble(asst_panel.ROLE_ASSISTANT)
            bubble.thinking_preference.connect(lane._remember_reasoning_preference)
            # 模拟用户亲手展开/收起（程序自己的收起走 `_thinking_guard`，不发这条信号）。
            bubble.thinking.append_reasoning("先看一眼")
            bubble.thinking.finish()
            assert bubble.thinking.toggle.isChecked() is False, "终态默认收起"
            bubble.thinking.toggle.setChecked(True)
            assert session_mod.reasoning_preference(config) is True
            bubble.thinking.toggle.setChecked(False)
            assert session_mod.reasoning_preference(config) is False
            bubble.thinking.toggle.setChecked(True)
            # 下一轮按记住的那一档重建投影（不必再问用户一次）。
            # 上一轮从未被消费（本用例只看视图），先把它收口：stdio 共享连接上一条队列
            # 只许一个占用方，未收口的回合会挡住下一次提交（见 test_harness_stdio_arbitration）。
            turn.close()
            again = lane.assistant().submit_turn(
                "想一想就好", session_id=panel.current_session_id(),
                turn_id="turn-preference-2", nonce="preference-2")
            assert again.view_projection.reasoning_expanded is True
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()
