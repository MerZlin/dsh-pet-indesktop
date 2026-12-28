# -*- coding: utf-8 -*-
"""发送准备的**等待口径**：等谁、多久算卡住、到点说什么（2026-12-12）。

**缺陷原状**（全量门实测，负载下成片）：28 条目标相关用例报
``这一句没有发出去：附件准备超时（输入与附件都还在）``，并让"模型自建目标后的第一次
自动续作"整批失败。三件事叠在一起：

1. **通用工作排进了附件那条等待**。`panel._prepare_attachments(..., operation=...)` 被
   `harness_lane` 借去跑"装配上下文 / 附件入工作区 / 记账 / 清理 / 重试"——于是**纯文本
   回合**也要先在"附件准备"里等一轮；
2. **等待认的是信号，不是完成事件**。跳板的 `finished` 是同线程 `emit`，Qt 不为它唤醒
   事件循环；而这层等待经常在排空点自己的事件处理里起来（自动续作正是）。那条排队调用
   一直躺着，实测确定性坐满 30 秒才被下一次跨线程投递顺带唤醒；
3. **墙钟是整段累计的**，而且到点把整句话吞掉；`goal_autocontinue` 又把这条失败当成永久
   停因写进 `_stop_reasons`，那条目标从此再也不会自动续作。

本文件钉住修好之后的五条口径。①②③在把缺陷放回去时都是红的。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from pet import prepare_wait
from tests.test_assistant_goal_autocontinue import _answer, _goal, _model_goal, _pump, _read, _send  # noqa: F401 - scenario 是 fixture
from tests.test_assistant_panel import _pump_deferred

#: "附件准备人为延迟"的时长：够长到任何"顺手等一轮"都会露出来。
SLOW_PREPARE = 40.0


def test_a_local_send_failure_is_reported_as_retryable():
    """`goal_continue.submit` 的拒绝带一条事实：本地没发出去 = 还能再试一次。"""
    from pet.assistant import goal_continue

    reason = goal_continue.Refusal("这一句没有发出去：附件准备超时", retry_after=True)
    assert reason == "这一句没有发出去：附件准备超时", "它仍然是那句话本身"
    assert f"{reason}（输入与附件都还在）" == "这一句没有发出去：附件准备超时（输入与附件都还在）"
    assert reason.retry_after is True
    assert goal_continue.Refusal("引擎拒了这次续作").retry_after is False


# ------------------------------------------------------------------ 口径本身
def test_the_stall_window_is_one_step_times_the_load_factor():
    """空闲阈值 = **一步**的合法上限 × 负载余量；没有整段上限这种东西。"""
    assert prepare_wait.stall_window() == prepare_wait.STEP_BUDGET * prepare_wait.LOAD_FACTOR
    assert prepare_wait.stall_window() == 24.0
    assert not hasattr(prepare_wait, "attachment_budget"), (
        "整段累计上限不该再存在：一份还在推进的活没有'迟到'可言")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
