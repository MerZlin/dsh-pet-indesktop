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
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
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
        (["cmd", "/c", "type", str(workspace / "panel.txt")] if sys.platform == "win32" else ["cat", str(workspace / "panel.txt")])))
    assert config.save() is True
    return config
