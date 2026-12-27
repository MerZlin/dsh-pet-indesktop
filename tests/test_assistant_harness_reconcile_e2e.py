# -*- coding: utf-8 -*-
"""D4.5-A1 产品端到端：**真的杀掉**一个正在执行工具的 Harness，再在面板上核对。

这条用例只做真实的事，没有替身：

1. 面板用真实 `pet-harness serve --stdio` 提交一轮，工具真的开始执行（`started` 是
   durable 记录，不是睡够多久猜的）；
2. 测试把**自己 spawn 的那个** serve 进程杀掉（pid 来自本 tmp 目录下的 supervisor
   状态文件；绝不碰别的进程）；
3. 重开面板、打开同一条会话：Harness 已经恢复成 `unknown` + `manual_required`，
   面板必须摆出「结果没核对」卡，并点名是哪一件 operation；
4. 写一条核对说明 + 选一个外部状态 → 记录落到 durable，卡变成"解冻结果 + 仍未知"，
   「继续」才变可用；全程不再有任何模型请求（脚本第二轮永远用不上）。

判据全部来自产品自己的投影（同一份 canonical），不另算一套。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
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
    HARNESS_BINARY is None or os.name != "nt",
    reason="a real pet-harness on Windows is required for the kill/restart path",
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
    config.set("assistant_harness_verify", "")
    # `test.sleep` is the probe that holds a tool open long enough to be killed mid-execution.
    # Since B14/F15 it is not in the production tool set: a caller that wants it says so, and
    # this is the product's own seam for that (`assistant_harness_args` goes to `pet-harness
    # serve` verbatim). Without it the model's call is an unknown tool, nothing ever starts,
    # and this test has no operation to reconcile.
    config.set("assistant_harness_args", ["--test-tools"])
    assert config.save() is True
    return config


def _harness_pid(lane) -> int:
    """**这个测试自己 spawn 的** serve 进程号（stdio 租约把 pid 挂在 transport 上）。"""
    assistant = lane.assistant()
    client = assistant.client()
    pid = int(getattr(getattr(client, "transport", None), "pid", 0) or 0)
    if pid:
        assert pid != os.getpid(), "never kill the test process itself"
    return pid


def _kill(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:  # pragma: no cover - Windows only test
        os.kill(pid, signal.SIGKILL)


def test_a_killed_unknown_operation_is_reconciled_from_the_panel(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 8000}}],
             "finishReason": "tool_use"},
            {"text": "the second turn must never be requested", "finishReason": "stop"},
        ])
        root = tmp_path / "config-root"
        config = _config(root, workspace=workspace, script=script)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        session_id = ""
        try:
            panel.set_input_text("sleep, then be killed")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            # 工具真的开始了：`started` 是 durable 记录，不是"等够了"。
            started = _pump(
                lambda: lane.turn is not None
                and any(row.state == "started" for row in lane.turn.view().tools),
                budget=90.0,
            )
            assert started, "the tool has to start before the kill"
            session_id = lane.harness_session_id()
            pid = _harness_pid(lane)
            assert pid, "the supervisor records the pid it spawned"
            _kill(pid)
            # 被杀之后这一轮没有终态可拿：界面按"结果未知"收场，不冒充完成。
            _pump(lambda: not panel._busy, budget=60.0)
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()

        # ---- 重开：Harness 恢复成 unknown，面板要摆出待核对项 --------------
        panel2 = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane2 = lane_mod.lane_for(panel2)
            assert lane2 is not None
            assert lane2.open_session(session_id), "同一条会话必须能重新打开"
            assert _pump(lambda: lane2._reconcile_card is not None, budget=90.0), (
                "重启之后必须给出「结果没核对」卡，而不是只有一段历史"
            )
            card = lane2._reconcile_card
            pending = tuple(lane2.last_view.reconcile_pending)
            assert pending, "待核对项要从 durable 事件里读出来"
            item = pending[0]
            assert item["operationId"], item
            assert item["turnId"], item
            # 卡上点名了这件操作，且没写说明就点不动确认。
            assert any(item["operationId"] in label.text() for label in card.item_labels)
            assert card.confirm_button.isEnabled() is False
            assert lane2.last_view.can_continue is False, "没人核对之前不许「继续」"

            card.note_edit.setText("I looked at the workspace myself: nothing was written")
            card.choice.setCurrentIndex(0)      # 已提交（用户自述）
            assert card.confirm_button.isEnabled() is True
            card.confirm_button.click()
            assert _pump(lambda: lane2._reconcile_card is not None
                         and "核对已记录" == lane2._reconcile_card.title_label.text(),
                         budget=60.0), "确认之后卡要变成结果行"

            view = lane2.last_view
            assert view.can_continue is True, "核对之后才允许继续"
            records = tuple(view.reconcile_records)
            assert records and records[0]["operationId"] == item["operationId"]
            assert records[0]["attestation"] == "user_attested"
            assert records[0]["reconcileOwner"] == "user"
            assert view.reconcile_pending == ()
            # 用户说"已提交"不等于产品说工具成功：行还是 outcome_unknown。
            row = next(row for row in view.tools if row.operation_id == item["operationId"])
            assert row.outcome == "outcome_unknown", row
            assert row.user_attested == "committed", row
            text = lane2._reconcile_card.detail_label.text()
            assert "用户自述" in text
            assert "已验证" not in text
        finally:
            lane_mod.close_lane(panel2)
            panel2.deleteLater()
            _pump_deferred()

    # 整条链路一次模型请求都没有为"核对"发生：脚本第二轮从未被取用。
    assert service.sent == [], "Harness 引擎开着时不许回落到 ChatService"
