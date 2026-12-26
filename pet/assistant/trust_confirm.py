# -*- coding: utf-8 -*-
"""开启「完全开放」档的**页内**二次确认（W69-F3，台账 F3 的最后两处模态之一）。

> 现状（2026-11-23 复审第三轮 #2）：设置页那一行执行授权与它的确认条已在 W69 删除
> （`settings.py` 的"权限档只活在顶栏"；`tests/test_exec_trust_settings.py::test_the_exec_trust_knob_has_no_settings_page_control_but_keeps_its_semantics` 等三处用例
> 断言页面上没有 `trust_confirm`）。本模块因此**当前没有调用方**，保留是为了不动它的
> 用例与下游接线面；它的文案一律取自 `harness_session.EXEC_TIER_LABELS` 这一张表，
> 所以即使被重新接上也不会说出退役叫法。

用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。** 所以"真的要把「每条都问」改成「不问」吗"这句话不再是一扇 `QDialog`，
而是复用 `inline_surface.InlineConfirmStrip` 的一条确认条，摆在**那一行说明的下面**
（`settings.AssistantSettingsDrawer` 用 `_place_state_label` 插进去）。

* **「暂时不用」**（默认方向；`Esc` 与直接回车都是它）：什么都不写——开关回关、磁盘零写入；
* **「开启完全开放」**：走既有的 `drawer._apply_exec_trust(True)`（先落盘、后生效、
  失败按真实档位回滚并说明），与旧框**同一条**写盘路径，不新开第二条。

## 为什么单独成模块

`settings.py` 近 2800 行，而"这句话怎么说、两个出口叫什么、确认之后调谁"是这一条验收的
全部内容，属于新职责；`settings.py` 只留三行钩子（建条、摆条、`_ask_trust_confirm` 委派）。

## 默认方向为什么不许是「开启」

这是把「工作区内」改成「完全开放」的那一下，所以默认方向必须是**不放开**：焦点在
「暂时不用」上，直接回车与 `Esc` 都落在它上面（`InlineSurface.on_return` 的默认实现就是
`cancel`），「开启完全开放」不是默认按钮（`InlineConfirmStrip` 已经把两颗按钮的
`autoDefault` / `default` 都关掉）。正文逐条写清真实边界——**入口受限 ≠ 代码受限**：
`py_run_file` 跑的是普通 Python，能做的事与手敲一条 python 命令一样；不是沙箱、不提权、
免打扰期间也会执行、每次都有记录、随时可关回逐条确认。
"""

from __future__ import annotations

from .harness_session import (EXEC_TIER_HOST_AUTO, EXEC_TIER_LABELS,
                              EXEC_TIER_WORKSPACE)
from .inline_surface import InlineConfirmStrip

#: 这一档与它退回去的那一档的名字**取自唯一词表**（复审第三轮 #2：这里曾自己写
#: 「免确认执行 / 逐条确认」，于是同一件事在设置页与顶栏又是两套叫法）。
TARGET_LABEL = EXEC_TIER_LABELS[EXEC_TIER_HOST_AUTO]
BACK_LABEL = EXEC_TIER_LABELS[EXEC_TIER_WORKSPACE]

#: 确认条的正文（改前 `QDialog` 里的那份正文逐字搬过来：五条边界一条不省）。
TEXT = (
    f"开启「{TARGET_LABEL}」之后，助手跑内置配方不再弹出确认框，直接执行。\n\n"
    "① 能提交的仍然只有内置的那几条配方；入口文件与参数被限制在工作区里。\n"
    "② 但被运行的代码仍可能读写工作区外的文件、访问网络、启动其他程序——用的是你"
    "当前的用户权限，不是沙箱，也不会提权。\n"
    "③ 免打扰或全屏期间也会执行。\n"
    "④ 每次执行都会留下一条记录，可以在「配方与执行状态」里查看。\n"
    f"⑤ 随时可以关掉，关掉之后立刻回到「{BACK_LABEL}」。"
)

#: 两个出口的措辞（与 `inline_surface` 那张确认条同一套：左边做、右边不做）。
CONFIRM_TEXT = f"开启{TARGET_LABEL}"
CANCEL_TEXT = "暂时不用"


class TrustConfirmStrip(InlineConfirmStrip):
    """页内确认条 +「开启完全开放 / 暂时不用」两个出口（键盘语义全部继承）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, confirm_text=CONFIRM_TEXT)
        self.cancel_button.setText(CANCEL_TEXT)
        self.cancel_button.setToolTip("Esc 也是这个：不放开，仍然每条都问你")
        self.confirm_button.setToolTip(
            f"写盘之后就生效：不再逐条问你，随时可以改回「{BACK_LABEL}」")
        self.setAccessibleName(f"开启「{TARGET_LABEL}」确认")


def build(drawer) -> TrustConfirmStrip:
    """建这条确认条并接好确认出口（抽屉只留一行调用）。"""
    strip = TrustConfirmStrip(drawer)
    strip.confirmed.connect(lambda: drawer._apply_exec_trust(True))
    return strip


def request(drawer) -> bool:
    """摆出这条确认（`drawer._ask_trust_confirm` 只调这一句）。

    **永远返回 False**：返回值回答的是"用户此刻已经确认了吗"——没有，答案要等用户在这
    两颗按钮上点一次，所以这一次点击一个字节都不写（开关由调用方回关）。
    """
    strip = getattr(drawer, "trust_confirm", None)
    if strip is None:      # 没有确认条 = 问不出口，按"不放开"办
        return False
    strip.ask(TEXT)
    return False
