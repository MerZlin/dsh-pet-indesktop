# -*- coding: utf-8 -*-
"""运行中点关闭的**页内**二次确认（W66-B1，台账 §B ①）。

用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。** 所以"真的要停掉正在跑的这一轮吗"这句话不是 `QMessageBox`、也不是第二扇
窗口，而是复用 `inline_surface.InlineConfirmStrip` 的一条页内确认条：

* **「不关」**（默认方向；`Esc` 与直接回车都是它，见 `InlineSurface` 的键盘口径）：
  什么都不动——不停回合、不关窗、不动草稿、不写盘；
* **「停并关闭」**：走面板既有的收口入口（`panel._release()` → 停服务 / 撤销这一轮 /
  收口队列 / 释放窗口），与空闲关窗**同一条**路径，不新开第二条。

## 顺序是契约（W70 修掉的真缺陷）

关窗那一趟里有三件事**做过就回不去**：收掉还没答的危险命令确认卡
（`_cancel_command_confirmation`）、把队列里没发的话搬回输入区并落草稿
（`flush_queue_to_input`）、把在途的附件取材作废（`_cancel_attachment_prepare`）。
它们原先无条件排在"要不要问一句"**之前**——于是用户在等附件时点关闭、屏上明明摆着
「不关」，那一句的取材**已经被取消**：点「不关」之后窗口还在、话却再也发不出去
（状态行会如实写 `窗口关掉了`，可用户的意图是"没关，继续"）。

现在口径是**先问、后收口**：

1. 看得见的忙窗先问（`asks`）。问这一下**零副作用**，上面三件一件都不做；
2. 用户答「不关」/ `Esc`：`event.ignore()` 收场，在途的取材照常放行、草稿不动；
3. 答「停并关闭」，或者**问不到人**（窗口隐藏 / 没有确认条）：这时才 `settle` 做那三件，
   再按既有策略收口——确认过 → `_release()` + 放行；问不到人 → 只隐藏 + 放行；
4. Harness 的「关窗继续跑」是用户在设置里**更早**做过的一次选择（`lane.on_close()`），
   保持原样：它返回 True 就照旧收口并放行（它自己要存的那份草稿先落），不问第二遍。

## 为什么单独成模块

`panel.py` 有行数预算守卫（8196），而"这句话怎么说、按钮在哪、什么时候拦、先问还是先
收口"是这一条验收的全部内容，属于新职责。面板骨架只留一行调用（`closeEvent` →
`close_window`），连建条那一次也在这里（`attach_close_confirm`）。

## 拦的是哪一次关窗

只有**看得见**的面板才谈得上"在页内问一句"：隐藏中的窗口收不到回答，那种关窗仍按既有
纪律收口（忙时只隐藏）。同理，用户已经在确认条上选了「停并关闭」的那一次关窗不再问
第二次——否则确认按钮会把自己拦在门外。
"""

from __future__ import annotations

from PySide6.QtWidgets import QDialog

from .inline_surface import InlineConfirmStrip

#: 确认条的正文：点名"这一轮还在跑"，说清"停下"，说清"已经做出来的东西不会丢"。
TEXT = (
    "这一轮还在跑。关掉窗口就会把它停在这里——剩下的步骤不再继续，"
    "已经做出来的内容留在会话记录里。"
)

#: 两个出口的措辞（与 `inline_surface` 里那张确认条同一套：左边做、右边不做）。
CONFIRM_TEXT = "停并关闭"
CANCEL_TEXT = "不关"


class CloseConfirmStrip(InlineConfirmStrip):
    """页内确认条 +「停并关闭 / 不关」两个出口（形态与键盘语义全部继承）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, confirm_text=CONFIRM_TEXT)
        self.cancel_button.setText(CANCEL_TEXT)
        self.cancel_button.setToolTip("Esc 也是这个：什么都不动，回合照常跑")
        self.confirm_button.setToolTip("停掉这一轮，然后关闭窗口")
        self.setAccessibleName("关窗前确认")


def attach_close_confirm(parent, layout, panel) -> CloseConfirmStrip:
    """建一条确认条、插到**主区页栈之外**（换页也看得见），并接好两个出口。

    插在细头下面而不是某一页里：用户可能在设置页/任务记录页上点关闭，确认条必须
    跟着窗口走，不能跟着页走。面板那一侧"用户已经确认过"的标记也在这里初始化，
    所以骨架文件只留一行调用（它的行数预算只剩个位数）。
    """
    panel._close_confirmed = False
    strip = CloseConfirmStrip(parent)
    strip.confirmed.connect(lambda: close_after_confirm(panel))
    layout.insertWidget(1, strip)
    return strip


def asks(panel) -> bool:
    """这一句问得出口吗：有确认条、窗口看得见（否则没人能回答）、用户还没确认过。

    问得出口就**把条摆出来**，除此之外一个副作用都不做（不动回合、不动队列、不动
    在途的取材、不写盘）。能不能"先问"正是本模块活着的那条口径。
    """
    strip = getattr(panel, "close_confirm", None)
    if strip is None:
        return False
    try:
        if not panel.isVisible():
            return False
    except RuntimeError:      # 已经被销毁：没什么可问的
        return False
    if getattr(panel, "_close_confirmed", False):
        return False
    strip.ask(TEXT)
    return True


def settle(panel, prepare_reason: str) -> None:
    """**确认收口之后**才做的三件事（问句没答之前一件都不许做，见模块文档）。

    1. 还没答的危险命令确认卡：跟着一起收（它的 worker 是 daemon，等在
       `broker.close()` 上；不关就会有一张卡对着一个已经关掉的窗）；
    2. 队列里还没发的话**搬回输入区并落草稿**（W9-UX：丢了就再也找不回来）；
    3. 在途的附件取材就此作废（P0-2：等待方会立刻收手，迟到的结果不派发）。

    顺序保持原样（收卡 → 搬队列 → 取材），因为它与"关窗这一趟"的其它步骤是同一份
    既有语义，本次只改**它发生在问句之后**。`prepare_reason` 是面板自己那句"为什么
    这一句不发了"（`panel.PREPARE_CLOSED`）——原话由面板拥有，这里只负责在正确的
    时机把它交出去，不另写一份文案。
    """
    panel._cancel_command_confirmation()
    panel.flush_queue_to_input()
    panel._cancel_attachment_prepare(prepare_reason)


def finish_busy_close(panel, event) -> None:
    """忙时关窗落到哪一边：确认过 → 收口 + 放行；问不到人 → 既有的"只隐藏" + 放行。

    * 用户已经在条上选了「停并关闭」→ 走与空闲关窗**同一套**收口（`_release()`：
      停服务 / 撤销这一轮 / 收口队列 / 释放窗口）再放行；
    * 问不到人（窗口隐藏、或没有确认条）→ K6B2 的原口径：**先 hide 再 accept**。
      Qt 的 `QDialog::closeEvent` 只在 `isVisible()` 时走 reject()/done()，先隐藏就
      不会发出 finished，entry 槽位、同一个 service/worker 与排队中的终态全部保留。
    """
    if getattr(panel, "_close_confirmed", False):
        panel._release()
        QDialog.closeEvent(panel, event)
        return
    panel._hide_while_busy()
    event.accept()


def close_window(panel, event, prepare_reason: str) -> None:
    """面板 `closeEvent` 的**全部编排**（骨架只留一行委派，顺序见模块文档）。

    四步，先问后收口：

    1. 忙（回合 / 补充 / 写盘屏障 / 在途取材任一未完）且设了「关窗继续跑」→ 既有策略：
       收口 + 放行，不问。`on_close()` 只在真的要 detach 时才动面板（存一次草稿），
       返回 False 时是纯判定——所以它可以先问。
    2. 忙且问得出口 → `event.ignore()` 走开：**一个副作用都不做**；
    3. 到这里才开始收口（`settle`），再按"确认过 / 问不到人"落定；
    4. 不忙 → 与空闲关窗逐位同一条：`_release()` + 放行。
    """
    if panel.property("petAppExit"):
        settle(panel, prepare_reason)
        panel._release()
        QDialog.done(panel, 0)
        event.accept()
        return
    busy = panel.has_live_work()
    if busy:
        lane = getattr(panel, "_harness_lane", None)   # R2：关窗策略（默认即停，设置里可改）
        if lane is not None and lane.on_close():
            settle(panel, prepare_reason)
            event.accept()
            return
        if asks(panel):
            event.ignore()
            return
    settle(panel, prepare_reason)
    if busy:
        finish_busy_close(panel, event)
        return
    panel._release()
    QDialog.closeEvent(panel, event)


def close_after_confirm(panel) -> None:
    """「停并关闭」：记下"问过了"，再走一次关窗（这一回 `asks` 放行）。"""
    panel._close_confirmed = True
    panel.close()
