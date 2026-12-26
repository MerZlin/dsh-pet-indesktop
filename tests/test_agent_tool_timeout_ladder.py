# -*- coding: utf-8 -*-
"""工具墙钟上限的"数值有主"守卫（2026-12-13，limits audit A19）。

这些上限不是工作预算，是"挂死判据"（本地读/写正常在毫秒级）。治理规矩只允许两种
来源：**一处声明 + 派生**，或者固定值带可复核的依据。本文件把那两条都钉成机器可查：

1. 本地文件工具只有一个基数，其余档位是它的整数倍——两个工具写着同一个语义却差
   一倍的漂移，会在这里立刻变红；
2. 每一档都不越过整轮预算（`TOOL_PHASE_BUDGET_SECONDS`）：越过的那一档永远用不上；
3. 目录档真的装得下 256 MB 复制上限（按 ≥0.4 MB/s 的慢盘算）；
4. 网络档等于 `WEB_RETRY` 的最坏时长：声明 3 次尝试，预算就必须容得下 3 次；
5. 记忆档容得下三层锁的最坏等待（`DEFAULT_LOCK_TIMEOUT_MS`）。
"""
from __future__ import annotations

from pet.chat import agent_tools
from pet.chat.fs_directory_ops import FS_COPY_MAX_BYTES
from pet.proactive.memory import DEFAULT_LOCK_TIMEOUT_MS

#: `ChatMemory` 的三层锁：进程内宽锁 / 跨进程 QLockFile / 本地文件窄锁（见 memory.py 文档）。
MEMORY_LOCK_LAYERS = 3
#: 目录档按这个慢盘下限核对：0.4 MB/s 已经比任何在售磁盘慢一个数量级。
SLOW_DISK_BYTES_PER_S = 400 * 1024


def test_local_file_tiers_are_one_base_times_a_small_integer():
    base = agent_tools.FS_LOCAL_STALL_TIMEOUT_S
    # 固定值本身也要有依据：200 KB 本地读在四个数量级之下，60 秒只拦"永远不返回"。
    assert base == 60.0
    tiers = {
        "FS_READ_TIMEOUT_S": 1,
        "FS_LIST_TIMEOUT_S": 1,
        "FS_ARCHIVE_TIMEOUT_S": 1,
        "FS_DISCOVERY_TIMEOUT_S": 2,
        "FS_DOCUMENT_TIMEOUT_S": 2,
        "FS_OFFICE_TIMEOUT_S": 2,
        "FS_WRITE_TIMEOUT_S": 5,
        "FS_DIRECTORY_TIMEOUT_S": 10,
    }
    for name, factor in tiers.items():
        assert getattr(agent_tools, name) == base * factor, (
            f"{name} 偏离了 {base} × {factor} 的档位：同一个语义又被写了第二个数")


def test_no_tool_timeout_exceeds_the_round_budget():
    budget = agent_tools.TOOL_PHASE_BUDGET_SECONDS
    longest = max(
        agent_tools.FS_READ_TIMEOUT_S,
        agent_tools.FS_LIST_TIMEOUT_S,
        agent_tools.FS_ARCHIVE_TIMEOUT_S,
        agent_tools.FS_DISCOVERY_TIMEOUT_S,
        agent_tools.FS_DOCUMENT_TIMEOUT_S,
        agent_tools.FS_OFFICE_TIMEOUT_S,
        agent_tools.FS_WRITE_TIMEOUT_S,
        agent_tools.FS_DIRECTORY_TIMEOUT_S,
        agent_tools.MEMORY_TOOL_TIMEOUT_S,
        agent_tools.WEB_TOOL_TIMEOUT_S,
    )
    assert longest == agent_tools.FS_DIRECTORY_TIMEOUT_S
    assert longest < budget, (
        f"单工具上限 {longest} 已不小于整轮预算 {budget}：这一档永远用不上")


def test_directory_tier_covers_the_copy_cap_on_a_slow_disk():
    effective_min = FS_COPY_MAX_BYTES / agent_tools.FS_DIRECTORY_TIMEOUT_S
    assert effective_min >= SLOW_DISK_BYTES_PER_S, (
        f"目录档只剩 {effective_min / 1024:.0f} KB/s 的有效吞吐下限，"
        f"低于慢盘假设 {SLOW_DISK_BYTES_PER_S / 1024:.0f} KB/s，"
        "复制 256 MB 上限会在正常慢盘上被判超时")


def test_web_tool_timeout_is_the_retry_policy_worst_case():
    policy = agent_tools.WEB_RETRY
    worst = (agent_tools.NET_SOCKET_TIMEOUT_MAX_S * policy.max_attempts
             + max(policy.max_delay, policy.max_wait) * (policy.max_attempts - 1))
    assert agent_tools.WEB_TOOL_TIMEOUT_S == worst, (
        "网络档不是 `WEB_RETRY` 的最坏时长：声明几次尝试，预算就得容得下几次")
    # 每一次尝试都有自己的 socket 上界，不能被退避挤掉最后一次。
    attempts = agent_tools.NET_SOCKET_TIMEOUT_MAX_S * policy.max_attempts
    assert agent_tools.WEB_TOOL_TIMEOUT_S > attempts


def test_memory_tier_covers_the_worst_case_lock_wait():
    worst_lock_wait = MEMORY_LOCK_LAYERS * DEFAULT_LOCK_TIMEOUT_MS / 1000.0
    assert agent_tools.MEMORY_TOOL_TIMEOUT_S >= 2 * worst_lock_wait, (
        f"记忆档 {agent_tools.MEMORY_TOOL_TIMEOUT_S} 秒容不下三层锁的最坏等待 "
        f"{worst_lock_wait} 秒（还要留出倍数量级余量）")


def test_unwired_tool_timeouts_stay_deleted():
    """屏幕/定时任务工具没有声明 `timeout_s`：就不许留一个没人读的数。

    要单独给它们限时是新增行为（走各自模块的 `ToolSpec`），不是一个常量的事。
    """
    for name in ("SCREEN_TOOL_TIMEOUT_S", "SCHEDULE_TOOL_TIMEOUT_S"):
        assert not hasattr(agent_tools, name), (
            f"{name} 又出现了：先给它接线，再留下这个数")
