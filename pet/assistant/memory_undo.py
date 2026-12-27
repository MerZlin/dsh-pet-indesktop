# -*- coding: utf-8 -*-
"""删除一条记忆之后那 **10 秒**的反悔窗口——判据与措辞（零 Qt、零 IO、零服务）。

## 为什么这一层单独存在

删除记忆的动作本身早就有了（`memory.mutate` 的 `forget`：写归档 + 30 天 `retainUntil`，
**不删行**），可它在界面上是一次性的：删错了只能知道"回收站是同页的一个勾选框"，再去一堆
行里找回刚才那条。这一段补的是"删完 10 秒内可以当场反悔"，而它有三条与窗口无关的判据：

1. **窗口是 10 秒**（`DEFAULT_UNDO_SECONDS`），以**服务端答复 `applied` 的那一刻**起算，
   不是按下按钮的那一刻——中间那次往返不该算进用户头上。
2. **同一时刻只有一个倒计时**（`:class:`UndoTray` 只持一条 `PendingUndo`）。连删两条时
   上一条当场落成"已在回收站"，两条并行倒计时会抢同一行「撤销」，那是最坏的形态：
   用户以为自己撤销了 A，其实撤销了 B。
3. **过期、被顶掉、失败各有各的话**，而且都不许写成"已撤销"——撤销是不是成立只能由
   回读到的状态说（写口在 `pet/chat/memory_client.py`，这里一个字都不碰）。

时钟是注入的（`clock`），所以 10 秒窗口在用例里不用真等 10 秒；措辞也都住在这一层，
Qt 壳只负责把它画出来。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

#: 撤销窗口（秒）。这个数字是产品口径（台账 D4：删除后 10 秒可反悔）。
DEFAULT_UNDO_SECONDS = 10.0

#: 反悔行右边那枚按钮的字（与整行文字拼起来就是用户看到的那一条）。
UNDO_SUFFIX = "· 撤销"

#: 撤销结束的两种原因：时间到 / 页面切走（切走之后那枚按钮已经不在眼前，挂着就是假承诺）。
REASON_TIMEOUT = "timeout"
REASON_HIDDEN = "hidden"

#: 那一条记忆现在在哪儿、怎么找回（过期与被顶掉时都要说清去处）。
WHERE_TO_FIND = "它在页面底部的回收站「已删除」那一组里（点开就能看到那一行，点那一行的「恢复」也能找回）"

#: 写口失败时那句话的前缀（`MemoryPage.apply` 的措辞，剥掉它免得套两层"没有成功"）。
_FAILURE_PREFIXES = ("恢复没有成功：", "删除没有成功：")


def failure_detail(message: str) -> str:
    """把判据层那句失败说明剥成"原因本身"（`撤销没有成功：<原因>` 只套一层）。"""
    text = str(message or "").strip()
    for prefix in _FAILURE_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return text.rstrip("。")


@dataclass(frozen=True)
class PendingUndo:
    """一次待撤销的删除（值对象：`deadline` 是绝对时刻，不在对象里走表）。"""

    entry_id: str
    deadline: float
    text: str = ""
    #: 被这次删除**顶掉**的那一条（空 = 没有顶掉别人；它已经不能在页内撤销了）。
    replaced: str = ""

    def remaining(self, now: float) -> float:
        return max(0.0, float(self.deadline) - float(now))

    def active(self, now: float) -> bool:
        """这一刻还撤得回来吗（到 deadline 就作废，不给"最后一毫秒"打折扣）。"""
        return float(now) < float(self.deadline)

    def seconds_left(self, now: float) -> int:
        """反悔行上那个数字：向下取整、下限 1。

        向下取整 = 显示的数字**永远不大于**真实剩余时间（宁可少说一秒）；下限 1 = 不会
        出现「还有 0 秒」却仍然能按的那一帧。所以 10 秒的窗口第一帧写 9 秒。
        """
        left = self.remaining(now)
        if left <= 0:
            return 0
        return max(1, int(left))


class UndoTray:
    """一次只有一个待撤销的删除，外加"上一次撤销是怎么结束的"那句话。

    状态只有三样：`_pending`（还撤得回来的那一次）、`_message`（已经结束的那句话）、
    以及注入的时钟。所有出口（`message` / `bar_text`）都按**现在**算，所以时间一到不用谁
    来推也会自己变成"过期"。
    """

    def __init__(self, seconds: float = DEFAULT_UNDO_SECONDS, *, clock=None) -> None:
        self._seconds = max(0.0, float(seconds))
        self._clock = clock or time.monotonic
        self._pending: PendingUndo | None = None
        self._message = ""

    # ---------------------------------------------------------------- 时钟
    def now(self) -> float:
        return float(self._clock())

    def window(self) -> float:
        return self._seconds

    # ---------------------------------------------------------------- 上膛
    def arm(self, entry_id: str, *, text: str = "", now: float | None = None) -> PendingUndo:
        """记下"刚删掉这一条"：顶掉上一条（它还撤得回来的话，就当场落成回收站那句话）。"""
        moment = self.now() if now is None else float(now)
        replaced = ""
        if self._pending is not None and self._pending.active(moment):
            replaced = self._pending.entry_id
        self._pending = PendingUndo(
            entry_id=str(entry_id),
            deadline=moment + self._seconds,
            text=str(text or ""),
            replaced=replaced,
        )
        self._message = ""
        return self._pending

    # ---------------------------------------------------------------- 读
    def pending(self, now: float | None = None) -> PendingUndo | None:
        """还撤得回来的那一次（`None` = 没有，或已经过期）。"""
        if self._pending is None:
            return None
        moment = self.now() if now is None else float(now)
        return self._pending if self._pending.active(moment) else None

    def armed(self, now: float | None = None) -> bool:
        return self.pending(now) is not None

    def message(self, now: float | None = None) -> str:
        """反悔行现在该显示的那一句（空串 = 这一页不显示反悔行）。"""
        moment = self.now() if now is None else float(now)
        pending = self.pending(moment)
        if pending is None:
            return self._message
        text = f"已删除 1 条（还有 {pending.seconds_left(moment)} 秒）"
        if pending.replaced:
            text += "；上一条的撤销已被这次删除顶掉（它也在回收站里，点那一行的「恢复」能找回）"
        return text

    def bar_text(self, now: float | None = None) -> str:
        """整条反悔行（含右边那枚「撤销」）；不可撤销时就是一句说明。"""
        message = self.message(now)
        if self.armed(now):
            return f"{message}{UNDO_SUFFIX}"
        return message

    # ---------------------------------------------------------------- 结束
    def expire(self, *, now: float | None = None, reason: str = REASON_TIMEOUT) -> str:
        """收掉撤销机会，并把"去哪儿找回"写成一句人话（没有待撤销项时是空操作）。"""
        if self._pending is None:
            return self._message
        self._pending = None
        when = "撤销时间已过" if reason != REASON_HIDDEN else "页面切走了、撤销跟着结束"
        self._message = f"已删除 1 条，{when}：{WHERE_TO_FIND}。"
        return self._message

    def settle(self, *, ok: bool, detail: str = "", where: bool = True) -> str:
        """撤销这次尝试的结论（`ok` 只由回读到的状态决定，不由按钮按没按决定）。"""
        self._pending = None
        if ok:
            self._message = "已撤销这次删除：那条记忆重新算作当前事实。"
            return self._message
        reason = failure_detail(detail) or "服务端没有给出原因"
        self._message = f"撤销没有成功：{reason}。"
        if where:
            self._message += "这条仍在回收站，点那一行的「恢复」也能再试一次。"
        return self._message

    def note(self, message: str) -> str:
        """既不是成功也不是失败的那种结局（已经恢复过了 / 这一页已经读不到它）。"""
        self._pending = None
        self._message = str(message or "")
        return self._message

    def clear(self) -> None:
        """撤销机会与那句话一起收掉（用户自己恢复过了，反悔行没有存在的理由）。"""
        self._pending = None
        self._message = ""
