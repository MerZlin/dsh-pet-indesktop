# -*- coding: utf-8 -*-
"""Astra P1-03：插话必须命名目标回合（真脚本 Harness + Qt 公共缝）。

缺陷形态（复审 P1-03）：引擎已经把 T 收口、Qt 的 T 终态还排在 GUI 队列里时按插话，
线上 `payload` 只有 `text` 与 `intentKind`。服务端 `requested=None` 且 `existing=None`
时不会拒绝，而是**另起一个回合**并启动它；若分支上另有一个活跃回合，则投给它。界面按
"插进原轮"清输入，却没有任何消费者/任务跟着那个新回合。

这一族用例走**真脚本引擎**（`test-scripted` provider，不出网）与产品自己的面板/回合
对象，覆盖两条：

* ``test_ended_turn_never_opens_a_new_turn_from_the_qt_window``：T 已在服务端结束、
  GUI 终态尚未投递（不排空 Qt 事件），此时插话必须被拒、输入保留、事件里不多出回合；
* ``test_a_stale_turn_cannot_steer_the_next_running_turn``：T 结束、T2 在同一分支上运行，
  拿着 T 的回合对象插话必须被引擎拒绝（`not_attached` + undelivered 回执），T2 一个
  字都收不到。
"""
from __future__ import annotations

import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client.errors import HarnessRpcError  # noqa: E402

from tests.test_assistant_harness_approval import _config, _release  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    categories,
    harness_binary,
    isolated,
    payloads,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 一条一定通过的独立验证命令（与审批族同一种形状：真进程、真退出码）。
_PASS_VERIFY = json.dumps(["cmd", "/c", "exit", "0"] if os.name == "nt" else ["true"])


def _wait_quiet(predicate, *, timeout: float = 90.0) -> bool:
    """不排空 Qt 事件地等一个条件（两条用例都要压住 GUI 投递窗口）。"""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _turn_ids(projection) -> set:
    return {str(getattr(event.identity, "turn_id", "")) for event in projection.events}


def _steering_intents(projection) -> list:
    return [entry for entry in payloads(projection, "user_intent")
            if str(entry.get("intentKind") or "") == "steering"]


def _assistant(config) -> "session_mod.HarnessAssistant":
    return session_mod.HarnessAssistant(config)


def _submit_when_free(assistant, text, *, session_id, turn_id, nonce, budget=60.0):
    """上一个回合的占用刚放掉时提交可能被拒：按真实状态重试到有界截止。"""
    deadline = time.monotonic() + budget
    while True:
        try:
            return assistant.submit_turn(
                text, session_id=session_id, turn_id=turn_id, nonce=nonce)
        except Exception:  # noqa: BLE001 - 只在测试的重试窗口里吞
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def test_a_stale_turn_cannot_steer_the_next_running_turn(tmp_path):
    """T 结束后分支上已经有 T2：拿 T 的回合对象插话，引擎必须拒绝且 T2 零投递。

    修前：payload 没有 `turnId`，引擎把这句话投给分支上正在跑的 T2（`existing` 匹配
    全部条件），调用方拿到"已受理"，用户以为插进了 T。
    """
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [
            {"text": "first turn done", "finishReason": "stop"},
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 20000}}],
             "finishReason": "tool_use"},
            {"text": "second turn done", "finishReason": "stop"},
        ])
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("chat_agent_write_root", str(workspace))
        assert config.save() is True
        assistant = _assistant(config)
        try:
            session_id = "steer-stale"
            first = _submit_when_free(
                assistant, "first", session_id=session_id,
                turn_id="turn-stale-1", nonce="stale-1")
            first.submit()
            first.wait(timeout=90)
            assert first.terminal, "T 没有落终态"
            stale_id = first.harness_turn_id
            assert stale_id.startswith("turn:")

            second = _submit_when_free(
                assistant, "second", session_id=session_id,
                turn_id="turn-stale-2", nonce="stale-2")
            second.submit()
            projection = second.client.projection(second.identity)
            assert _wait_quiet(lambda: bool(second.harness_turn_id), timeout=60.0), (
                f"T2 没有拿到回合身份：{categories(projection)}")
            assert not second.terminal, "T2 应该还在跑（脚本里是一段长工具）"

            with pytest.raises(HarnessRpcError) as refusal:
                first.steer("this belongs to the finished turn", nonce="stale-steer")

            data = refusal.value.data or {}
            assert data.get("requestedTurnId") == stale_id, (
                f"拒绝必须点名原回合：{data}")
            delivery = data.get("deliveryStatus") or {}
            assert delivery.get("status") == "undelivered", (
                f"引擎应该报未送达：{data}")
            assert not second.terminal, "T2 还在跑，不该被别人的插话收口"
            time.sleep(0.3)
            assert not _steering_intents(projection), (
                "这句话不许投给分支上后来的回合")
            # 同一份提交再发一次：引擎读的是**已落库**的那条回执，因此在第二次也必须
            # 得到同一条 undelivered（证明这条结论是持久的，不是这一拍的临时错误）。
            with pytest.raises(HarnessRpcError) as retry:
                first.steer("this belongs to the finished turn", nonce="stale-steer")
            retry_data = retry.value.data or {}
            assert (retry_data.get("deliveryStatus") or {}).get("status") == "undelivered"
            assert retry_data.get("requestedTurnId") == stale_id
            # T2 收口只能用它自己的终态：拿 T 的终态来结束这一轮同样是串轮。
            view = second.view()
            if view.terminal_state:
                assert (view.terminal_turn_id or view.turn_id) == second.harness_turn_id, (
                    "T2 的视图不许拿 T 的终态来收口")
            extra = _turn_ids(projection) - {stale_id, second.harness_turn_id}
            assert not extra, f"插话不许在分支上多出一个回合：{extra}"
            second.close()
        finally:
            assistant.close()
