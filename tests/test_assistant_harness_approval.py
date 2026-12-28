# -*- coding: utf-8 -*-
"""R2-Wiring：审批卡与失败出口（真机 stdio，Qt offscreen）。

这三条是这一轮补上的用户可见闭环：

1. **审批有卡**：审批请求到面板就画一张可点的「允许并记住 30 分钟 / 不允许」卡（沿用
   问题卡的样式），点一下真的走 `approval.respond` 第二跳，工具因此放行，终态由投影判定；
2. **失败有出口**：失败/预算终态出现「继续 / 重试」卡（复用面板既有的恢复卡），
   继续把上一轮的事实带进新回合，重试把原来那句话重新提交——两者都在同一个
   会话/分支上，不重放旧动作；
3. **同一份投影**：卡片上的状态、气泡正文、任务记录与 headless 结论仍然同源。

隔离：数据根与 Harness store 都在 tmp 下，脚本 provider，无真实模型调用、无真实凭据。
"""
from __future__ import annotations

import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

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


def _config(base: Path, *, workspace: Path, script: Path, verify, approval="allow") -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", approval)
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("assistant_harness_verify", verify)
    assert config.save() is True
    return config
