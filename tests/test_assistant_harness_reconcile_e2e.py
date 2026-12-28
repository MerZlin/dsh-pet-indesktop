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
