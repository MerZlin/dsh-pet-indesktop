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
4. 设为「关窗继续跑」的 Harness 回合也先展示后果；确认后只隐藏面板、保留回合——
   **但这一轮不再接受 schedule 委托**（卡撤回、迟到的定向帧不挂卡不提交，见
   `HarnessLane.on_close`）。普通 `hide()` 不撤：那条策略是"窗口看不见了"，不是
   "用户明确关掉了这一轮"。

## 为什么单独成模块

`panel.py` 有结构行数预算守卫，而"这句话怎么说、按钮在哪、什么时候拦、先问还是先
收口"是这一条验收的全部内容，属于新职责。面板骨架只留一行调用（`closeEvent` →
`close_window`），连建条那一次也在这里（`attach_close_confirm`）。

## 拦的是哪一次关窗

只有**看得见**的面板才谈得上"在页内问一句"：隐藏中的窗口收不到回答，那种关窗仍按既有
纪律收口（忙时只隐藏）。同理，用户已经在确认条上选了「停并关闭」的那一次关窗不再问
第二次——否则确认按钮会把自己拦在门外。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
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
KEEP_TEXT = "关掉窗口后，这一轮会继续在后台跑。重新打开助手可以查看进度。"

#: 「续跑」那一档在**这一轮正等你**时不能说"会继续跑"（2026-12-05，审计榜第 3 条）：
#: 关窗之后它不会自己往下走，用户回来必须先把这一问答掉。两句各自点名等的是什么。
KEEP_WAITING_ANSWER = (
    "这一轮正在等你回答：关掉窗口后它不会自己往下走，你回来答了这一问它才继续。"
)
KEEP_WAITING_APPROVAL = (
    "这一轮正在等你授权：关掉窗口后它不会自己往下走，你回来批了这一条它才继续。"
)


def waiting_for_user(panel) -> str:
    """这一轮此刻是不是**在等你**（等回答 / 等授权）：是就给一句如实的话，否则空串。

    **从真实状态派生**，不按"关窗继续跑"这个偏好猜：偏好只说"关窗后要不要保留这一轮"，
    它管不了"这一轮现在停在谁手里"。真源是 lane 自己那两张卡（`pending_question` 已经
    排除过点过的截止时间，`pending_approvals` 就是还没答的那几条）。
    """
    lane = getattr(panel, "_harness_lane", None)
    if lane is None:
        return ""
    question = getattr(lane, "pending_question", None)
    try:
        if callable(question) and question() is not None:
            return KEEP_WAITING_ANSWER
    except RuntimeError:          # 卡已被销毁：那就不算"还在等"
        pass
    approvals = getattr(lane, "pending_approvals", None)
    try:
        if callable(approvals) and approvals():
            return KEEP_WAITING_APPROVAL
    except RuntimeError:
        pass
    return ""


def keeps_running(panel) -> bool:
    lane = getattr(panel, "_harness_lane", None)
    return bool(lane is not None and lane.can_keep_running_on_close())


def sync_close_tooltip(panel) -> None:
    button = getattr(panel, "close_button", None)
    if button is None:
        return
    if not panel.has_live_work():
        text = "关闭并释放窗口"
    elif keeps_running(panel):
        text = waiting_for_user(panel) or "关闭窗口（这一轮会在后台继续跑完）"
    else:
        text = "关闭窗口（确认后停止这一轮）"
    button.setToolTip(text)


class _CloseTooltip(QObject):
    def eventFilter(self, button, event) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.ToolTip:
            sync_close_tooltip(button.window())
        return False


def attach_close_tooltip(button) -> None:
    # 鼠标按下时保留原编辑焦点，键盘仍能 Tab 到关闭键。
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    button._close_tooltip_filter = _CloseTooltip(button)
    button.installEventFilter(button._close_tooltip_filter)


class CloseConfirmStrip(InlineConfirmStrip):
    """页内确认条；确认键的措辞与所选策略一致，键盘仍默认不关。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, confirm_text=CONFIRM_TEXT)
        self.cancel_button.setText(CANCEL_TEXT)
        self.cancel_button.setToolTip("Esc 也是这个：什么都不动，回合照常跑")
        self.setAccessibleName("关窗前确认")
        #: 上一次摆条时用的那两个事实（策略 / 此刻是否在等你）：确认键的回调按它们工作。
        self.keep = False
        self.waiting = ""

    def ask_close(self, *, keep: bool, waiting: str = "") -> None:
        """摆出后果。`waiting` 非空 = 这一轮此刻正等你（回答 / 授权），那一句优先。

        "会继续在后台跑"是**有条件的真话**：只有这一轮自己往下走的时候才成立。它正停在
        你手里的时候写成那样，就是让人放心地离开一个不会自己动的东西。
        """
        self.keep = keep
        self.waiting = str(waiting or "")
        self.confirm_button.setToolTip(
            "关闭窗口，这一轮继续在后台跑" if keep else "停掉这一轮，然后关闭窗口")
        if keep and self.waiting:
            self.ask(self.waiting, "关闭窗口")
            return
        self.ask(KEEP_TEXT if keep else TEXT, "关闭窗口" if keep else CONFIRM_TEXT)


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
    strip.ask_close(keep=keeps_running(panel), waiting=waiting_for_user(panel))
    return True


def settle(panel, prepare_reason: str) -> bool:
    """**确认收口之后**才做的三件事（问句没答之前一件都不许做，见模块文档）。

    1. 还没答的危险命令确认卡：跟着一起收（它的 worker 是 daemon，等在
       `broker.close()` 上；不关就会有一张卡对着一个已经关掉的窗）；
    2. 队列里还没发的话**搬回输入区并落草稿**（W9-UX：丢了就再也找不回来）；
    3. 在途的附件取材就此作废（P0-2：等待方会立刻收手，迟到的结果不派发）。

    返回队列交接结果。写失败时直接否决本次关闭，避免同一手势经 `_release` 和
    `done` 重试，导致失败提示消失。`prepare_reason` 是面板自己那句"为什么
    这一句不发了"（`panel.PREPARE_CLOSED`）——原话由面板拥有，这里只负责在正确的
    时机把它交出去，不另写一份文案。
    """
    panel._cancel_command_confirmation()
    flushed = panel.flush_queue_to_input()
    panel._cancel_attachment_prepare(prepare_reason)
    return flushed.ok


def finish_busy_close(panel, event) -> None:
    """忙时关窗落到哪一边：确认过 → 收口 + 放行；问不到人 → 既有的"只隐藏" + 放行。

    * 用户已经在条上选了「停并关闭」→ 走与空闲关窗**同一套**收口（`_release()`：
      停服务 / 撤销这一轮 / 收口队列 / 释放窗口）再放行；
    * 问不到人（窗口隐藏、或没有确认条）→ K6B2 的原口径：**先 hide 再 accept**。
      Qt 的 `QDialog::closeEvent` 只在 `isVisible()` 时走 reject()/done()，先隐藏就
      不会发出 finished，entry 槽位、同一个 service/worker 与排队中的终态全部保留。
    """
    if getattr(panel, "_close_confirmed", False):
        _release_and_close(panel, event)
        return
    panel._hide_while_busy()
    event.accept()


def close_window(panel, event, prepare_reason: str) -> None:
    """面板 `closeEvent` 的**全部编排**（骨架只留一行委派，顺序见模块文档）。

    四步，先问后收口：

    1. 忙且问得出口 → 展示关闭后果，`event.ignore()`，不动回合或草稿；
    2. 确认后才 `settle`；设置为继续且确有 Harness 回合时，只隐藏窗口，并把这一轮的
       schedule 授权交回去（`confirmed=` 只认真实确认过的那一趟，普通 `hide()` 不撤）；
    3. 其它忙窗按「确认过 / 问不到人」落定；
    4. 不忙 → 与空闲关窗逐位同一条：`_release()` + 放行。
    """
    exiting = panel.property("petAppExit")
    busy = not exiting and panel.has_live_work()
    if busy and asks(panel):
        event.ignore()
        return
    if not settle(panel, prepare_reason):
        event.ignore()
        return
    if exiting:
        if not panel._release():
            event.ignore()
            return
        QDialog.done(panel, 0)
        event.accept()
        return
    if busy:
        lane = getattr(panel, "_harness_lane", None)
        if lane is not None and lane.on_close(confirmed=getattr(panel, "_close_confirmed", False)):
            event.accept()
            return
        finish_busy_close(panel, event)
        return
    _release_and_close(panel, event)


def _release_and_close(panel, event) -> None:
    # QDialog.closeEvent 经 reject 再进面板 done，失败后不能让同一手势又试一次。
    if not panel._release():
        event.ignore()
        return
    QDialog.closeEvent(panel, event)


def close_after_confirm(panel) -> None:
    """策略若在确认条打开期间变化，先展示新的后果，不用旧确认放行。"""
    if panel.has_live_work() and panel.close_confirm.keep != keeps_running(panel):
        asks(panel)
        return
    panel._close_confirmed = True
    try:
        panel.close()
    finally:
        panel._close_confirmed = False
