# -*- coding: utf-8 -*-
"""自动压缩的**用户面**：状态怎么说、熔断之后怎么救（P2 #10）。

为什么单独成模块：`panel.py` 有行数预算守卫（8196），而"暂停了怎么显示、重试按钮接
哪条真实入口"是这一条验收的全部内容；面板只留两处钩子（`refresh_compaction` 里一句
`note_state`，以及一个一行的 `_compaction_display` 别名）。

## 熔断与本模块的边界

熔断**本身**在 `pet.chat.compaction`：连续失败到 `FAILURE_STREAK_LIMIT` 就不再派发压缩
（`reset_guard` 是它给的唯一重置入口）。本模块只做两件事：

* `display(state)`：把真实字段翻成"行文案 / 悬停 / 状态属性"（原来的
  `panel._compaction_display` 逐字搬过来，既有测试钉着）；
* `retry(panel)`：用户按「再试一次」时调用 `compaction.reset_guard`——**不重启、不新开
  会话**，只把熔断计数与 refill 闸清零；下一次派发就真的会再试一次，再失败就再从 1 数到
  上限。一次点击对应一次重置，不存在自动重试循环。
"""

from __future__ import annotations

import logging

from . import terminal_report

log = logging.getLogger(__name__)

#: 「再试一次」那枚按钮的字（唯一出处；面板与用例都读它）。
RETRY_LABEL = "再试一次"


def compact_chars(count: int) -> str:
    """省略字数的短写法：1234 字 → 「1.2k 字」。"""
    value = max(0, int(count or 0))
    if value >= 1000:
        return f"{value / 1000:.1f}k 字"
    return f"{value} 字"


def display(state) -> tuple:
    """压缩状态 → (行文案, 悬停明细, 状态属性)。

    只读 `pet.chat.compaction.CompactionState` 的真实字段：``inflight`` = 开始了；
    ``failed`` = 异常（带类型名）；正常收口后看 ``outcome``（ok / empty / skipped /
    commit_failed）与省略量。**没有发生过的会话一律空串**——不主动说一句"没压缩"。

    9A2b：熔断事实也要如实说。连续失败到上限时说"已暂停"（不是一个会重试下去的姿态）；
    压完仍在阈值以上（rapid-refill）时把"暂缓"写进悬停明细——**既有分支的文案一个字
    没改**（有既有测试钉着），新事实只加新的分支/明细。
    """
    if state is None:
        return "", "", ""
    from ..chat.compaction import FAILURE_STREAK_LIMIT

    current = str(getattr(state, "state", "") or "")
    outcome = str(getattr(state, "outcome", "") or "")
    omitted_messages = int(getattr(state, "omitted_messages", 0) or 0)
    omitted_chars = int(getattr(state, "omitted_chars", 0) or 0)
    streak = int(getattr(state, "failure_streak", 0) or 0)
    refill = getattr(state, "refill", None)
    refill_blocked = bool(getattr(refill, "blocked", False))
    paused = streak >= FAILURE_STREAK_LIMIT
    amount = ""
    if omitted_messages:
        amount = f"省略 {omitted_messages} 条较早消息（约 {compact_chars(omitted_chars)}）"
    if current == "inflight":
        return ("正在压缩较早的对话…",
                "后台正在把较早的对话收成一段摘要，不影响这一轮的回答。" +
                (f"这一批{amount}。" if amount else ""), "")
    if current == "failed" or outcome == "failed":
        reason = str(getattr(state, "failure", "") or "") or "未知原因"
        if paused:
            return (terminal_report.COMPACTION_PAUSED_STATE,
                    f"压缩连续失败 {streak} 次，已暂停自动压缩（上次失败：{reason}）；"
                    "对话照常。点「再试一次」会立刻恢复，下一轮提问时重试"
                    "（不用重启，也不用新开对话）。", "failed")
        return (terminal_report.COMPACTION_FAILED_STATE,
                f"上次压缩失败：{reason}。下一轮会重试，对话照常继续。", "failed")
    if outcome == "ok":
        tooltip = (f"较早的对话已经收成摘要：{amount or '已更新摘要'}。" if amount
                   else "较早的对话已经收成摘要。")
        if refill_blocked:
            tooltip += ("压完之后未覆盖历史仍在阈值以上，自动压缩已暂停，"
                        "等新增历史足够多再试（也可以点「再试一次」现在就试）。")
        return (f"已压缩 {omitted_messages} 条" if omitted_messages else "已压缩",
                tooltip, "")
    if outcome == "empty":
        return ("压缩没完成", "模型这次没有给出摘要正文，历史保持原样；下一轮会再试。",
                "stopped")
    if outcome == "skipped":
        return ("压缩已跳过", "这一批历史已经不属于当前场景，本次不做摘要（历史保持原样）。",
                "stopped")
    if outcome == "commit_failed":
        if paused:
            return (terminal_report.COMPACTION_PAUSED_STATE,
                    f"压缩连续失败 {streak} 次，已暂停自动压缩（最近一次没能写进会话文件）；"
                    "对话照常。点「再试一次」会立刻恢复，下一轮提问时重试。", "failed")
        return (terminal_report.COMPACTION_UNWRITTEN_STATE,
                "摘要没能写进会话文件，历史保持原样；下一轮会再试。", "failed")
    # 还没有结果码、但闸门已经拦下了派发（拒绝期里，界面同样不许静默）。
    if paused:
        return (terminal_report.COMPACTION_PAUSED_STATE,
                f"压缩连续失败 {streak} 次，已暂停自动压缩；对话照常。"
                "点「再试一次」会立刻恢复，下一轮提问时重试。",
                "failed")
    if refill_blocked:
        return (terminal_report.COMPACTION_DEFERRED_STATE,
                "上一次压缩没有减少未覆盖历史（压了等于没压），已暂停自动压缩，"
                "等新增历史足够多再试（也可以点「再试一次」现在就试）。", "stopped")
    return "", "", ""


def note_state(panel, session_id: str, state) -> None:
    """把"暂停/暂缓"挂到问题行上，并带上那枚「再试一次」；不暂停就收掉自己那条。

    只登记**这一条**问题（键 `PROBLEM_COMPACTION`），不动别人的；状态行那句话仍由
    `panel._set_compaction_text` 说（同一份 `display()` 出处）。
    """
    from .problem_notice import PROBLEM_COMPACTION

    sid = str(session_id or "")
    text, tooltip, _kind = display(state)
    paused = False
    if state is not None:
        from ..chat.compaction import guard_for

        guard = guard_for(state)
        paused = bool(guard.blocked)
    if not sid or not paused:
        panel._clear_problem(PROBLEM_COMPACTION)
        return
    panel._set_problem(
        PROBLEM_COMPACTION, text or terminal_report.COMPACTION_PAUSED_STATE,
        detail=tooltip,
        action=(RETRY_LABEL, lambda: retry(panel)))


def retry(panel) -> bool:
    """「再试一次」的真实入口：重置这条会话的熔断，然后按真源重画状态。

    返回是否真的重置了什么（没被拦的会话不假装"已恢复"）。**不碰**摘要与覆盖范围，
    也不发起第二次压缩：下一次派发照旧走 `schedule_compaction_for`。
    """
    from ..chat.compaction import reset_guard

    sid = str(getattr(panel, "_compaction_session", "") or "") or str(
        panel._current_session_id() or "")
    if not sid:
        return False
    changed = reset_guard(sid)
    from .problem_notice import PROBLEM_COMPACTION

    panel._clear_problem(PROBLEM_COMPACTION)
    panel.refresh_compaction(sid)
    if changed:
        panel._set_state(
            "已恢复自动压缩 · 下一轮提问会再试一次（不用重启，也不用新开对话）")
    else:
        panel._set_state("自动压缩本来就没有暂停")
    return changed


__all__ = ["RETRY_LABEL", "compact_chars", "display", "note_state", "retry"]
