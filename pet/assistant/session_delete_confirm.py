# -*- coding: utf-8 -*-
"""会话删除的**页内**确认条（W69-F3，台账 F3 的最后两处模态之一）。

用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。** 所以"真的要删掉这条会话吗"这句话不再是一个 `QMessageBox`，而是复用
`inline_surface.InlineConfirmStrip` 的一条确认条：

* **「不删」**（默认方向；`Esc` 与直接回车都是它，见 `InlineSurface` 的键盘口径）：
  什么都不动——会话文件、工作记录、任务账本、事件流水、计量、草稿全部原样；
* **「删除」**：走面板既有的真删路径（`panel._delete_session_now`：会话文件 + 六份侧车
  一起走），与改前**同一条**路径，不新开第二条。

## 为什么单独成模块

`panel.py` 有行数预算守卫（8196）。"这句话怎么说、按钮在哪、点完由谁去删"是这一条验收
的全部内容，属于新职责；面板骨架只留钩子（import 一行、建条一行、`_confirm_delete_session`
委派一行、真删入口一个 def）。

## 挂在哪儿

与关窗确认条同一个位置——主区**页栈之外**（`layout.insertWidget(2, …)`，紧跟
`close_confirm` 插在 1 之后）：用户可能在设置页/任务记录页上点删除（会话行的 `×` 与
`···` 菜单在侧栏，常驻可见），确认条跟着窗口走，不跟着页走。
"""

from __future__ import annotations

from .inline_surface import InlineConfirmStrip

#: 确认条的正文：点名目标 + 说清不可撤销（改前 `QMessageBox` 的那句话一个字都没少）。
TEXT = "删除会话「{title}」？会话文件会从磁盘里删掉——没有回收站，删了不能恢复。"

#: 两个出口的措辞（与 `inline_surface` 那张确认条同一套：左边做、右边不做）。
CONFIRM_TEXT = "删除"
CANCEL_TEXT = "不删"


class SessionDeleteConfirmStrip(InlineConfirmStrip):
    """页内确认条 +「删除 / 不删」两个出口（形态与键盘语义全部继承）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, confirm_text=CONFIRM_TEXT)
        # 「删除」是**永久**删除（会话文件 + 六份侧车一起走，没有回收站），所以它是全仓
        # 唯一走 danger 那一档的动作按钮：`[danger="true"]`（失败色描边 + hover 底色）
        # 而不是实心主色。`primary` 显式清掉——两档同时为真就是双真值，视觉按哪一条说不清。
        # 默认方向不受影响：焦点仍在「不删」，回车与 Esc 都不删。
        self.confirm_button.setProperty("primary", False)
        self.confirm_button.setProperty("danger", True)
        self.cancel_button.setText(CANCEL_TEXT)
        self.cancel_button.setToolTip("Esc 也是这个：什么都不删，会话原样留着")
        self.confirm_button.setToolTip("把这条会话从磁盘删掉（不可恢复）")
        self.setAccessibleName("删除会话确认")


def attach(parent, layout, panel) -> SessionDeleteConfirmStrip:
    """建一条确认条、插到**主区页栈之外**（换页也看得见），并接好两个出口。

    待删会话的 id 记在面板上（`_pending_delete_session`）：确认条只管问，不认得任何
    业务对象，所以"删哪一条"由面板那一侧记住。面板骨架因此只留一行调用。
    """
    panel._pending_delete_session = ""
    strip = SessionDeleteConfirmStrip(parent)
    strip.confirmed.connect(lambda: _delete_pending(panel))
    strip.cancelled.connect(lambda: _forget_pending(panel))
    layout.insertWidget(2, strip)
    return strip


def request(panel, title: str) -> bool:
    """摆出这条确认（`panel._confirm_delete_session` 只调这一句）。

    **永远返回 False**：返回值回答的问题是"用户此刻已经确认了吗"——没有，答案要等用户
    在页内那两颗按钮上点一次。所以调用的那一次什么都不删（与改前"取消"同一个方向：
    宁可少删一次，不可多删一次），确认之后的真删由 `confirmed` 走回面板。
    """
    strip = getattr(panel, "session_delete_confirm", None)
    if strip is None:      # 没有确认条 = 问不出口，按"没确认"办
        return False
    strip.ask(TEXT.format(title=str(title or "").strip() or "新对话"))
    return False


def _delete_pending(panel) -> None:
    """用户在条上点了「删除」：把记着的那一条交给面板真删。"""
    session_id = str(getattr(panel, "_pending_delete_session", "") or "")
    panel._pending_delete_session = ""
    if session_id:
        panel._delete_session_now(session_id)


def _forget_pending(panel) -> None:
    """「不删」/ `Esc`：只忘掉目标，磁盘一个字节都不动。"""
    panel._pending_delete_session = ""
