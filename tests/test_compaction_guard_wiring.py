# -*- coding: utf-8 -*-
"""9A2b 收尾：熔断原因必须在**两处聊天装配口**都真的传到降级段。

为什么单独一个文件：这一批已经出现过一次"单元测试绿、生产没接线"的坑（
`_fit_planner_budget` 两处调用没传 `spill`）。熔断是全局机制，被它停掉自动压缩的
会话不限于助手，所以两处 `build_messages(...)` 装配口都必须传 `degrade_state`；
只测 `render_degraded_history` 是测不出接线漏的，这里用**源码级接线断言**钉住。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.chat import compaction  # noqa: E402
from pet.chat.compaction import guard_status_for  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.prompt import PromptBuilder  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
SURFACES = (
    REPO / "pet" / "chat" / "session_controller.py",
    REPO / "pet" / "quick_chat.py",
)


@pytest.fixture(autouse=True)
def _isolated_state():
    with compaction._inflight_lock:
        saved = dict(compaction._states)
        compaction._states.clear()
        compaction._inflight.clear()
    try:
        yield
    finally:
        with compaction._inflight_lock:
            compaction._states.clear()
            compaction._states.update(saved)
            compaction._inflight.clear()


# ---------------------------------------------------------------- 读数入口

def test_idle_session_reports_no_guard_and_empty_status():
    """没被拦时必须是空串——否则降级段会凭空多出一段"已暂停"的谎。"""
    assert guard_status_for("never-seen") == ""
    assert guard_status_for("") == ""
    assert guard_status_for(None) == ""


def test_failure_streak_reaches_the_status_string():
    limit = compaction.FAILURE_STREAK_LIMIT
    compaction._remember_state_locked(
        "s-fail", "failed", "RuntimeError", outcome="failed", failure_streak=limit)
    assert guard_status_for("s-fail") == f"{compaction.GUARD_FAILURE_STREAK}:{limit}"


def test_refill_block_reaches_the_status_string():
    blocked = compaction.refill_guard((0, 0), (0, 0))
    assert blocked.blocked is True
    compaction._remember_state_locked(
        "s-refill", "idle", "", outcome="ok", failure_streak=0, refill=blocked)
    assert guard_status_for("s-refill") == compaction.GUARD_REFILL


# ---------------------------------------------------------------- 接线

@pytest.mark.parametrize("path", SURFACES, ids=lambda item: item.name)
def test_every_chat_surface_passes_the_guard_into_the_degraded_block(path):
    """每个装配口都必须把 `guard_status_for(...)` 交给 `build_messages`。

    断言的是"这一段真实源码里同时出现 build_messages 与 degrade_state=guard_status_for"——
    少了任何一处，那个窗的自动压缩被停掉时用户看不到原因。
    """
    source = path.read_text(encoding="utf-8")
    assert "build_messages(" in source, f"{path.name} 里没有 build_messages 调用"
    assert "degrade_state=guard_status_for(" in source, (
        f"{path.name} 没有把熔断读数传给降级段（自动压缩被停掉时这里会沉默）")


# ---------------------------------------------------------------- 端到端文案

def test_the_status_string_actually_reaches_the_system_prompt():
    """给降级段一个熔断 status，system 里必须出现"已暂停自动压缩"。"""
    from datetime import datetime

    history = [ChatMessage("user", "早前的话" * 40, message_id="m1"),
               ChatMessage("assistant", "早前的回答" * 40, message_id="m2")]
    settings = _settings()
    now = datetime.now().astimezone()
    plain = PromptBuilder().build_messages(
        settings, "", history, "你好", now=now)
    blocked = PromptBuilder().build_messages(
        settings, "", history, "你好", now=now,
        degrade_state=f"{compaction.GUARD_FAILURE_STREAK}:3")
    plain_system = plain[0]["content"] if isinstance(plain[0]["content"], str) else ""
    blocked_system = blocked[0]["content"]
    assert "已暂停自动压缩" not in plain_system, "没有熔断时不许凭空出现暂停字样"
    assert "已暂停自动压缩" in blocked_system
    assert "已压缩" not in blocked_system, "熔断不是成功，文案不许说已压缩"


def _settings():
    class _S:
        default_system_prompt = "你是肥鱼。"
        history_message_limit = 1
        history_char_limit = 100
        auto_compact = True
    return _S()
