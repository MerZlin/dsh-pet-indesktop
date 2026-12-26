# -*- coding: utf-8 -*-
"""输入区底部那行提示不许把输入区撑宽（台账 F4 / H0-W66）。

改前现场（offscreen 实测）：`ChatComposer._flash_notice()` 把**整条**被拒原因写进
`hint`，而那个 QLabel 既不换行也不省略 ⇒ 一句话有多少字它就要多少宽。73 个字的真实
拒绝文案（`memory.CREDENTIAL_REJECT_NOTICE` 与 `AUTOMATIC_PROMOTION_REJECT_NOTICE`
按「钉为记忆被拒」那条链拼起来的样子）把 `ChatComposer.minimumSizeHint().width()`
从 **269px** 顶到 **976px**，发送按钮跟着被挤出视口。

三条判据（数字写死，不靠"看起来还行"）：

1. 长提示下输入区最小宽 ≤ 320px；
2. 长提示下最小宽与**默认那句**的差 ≤ 8px —— 这一行永远不向布局多要，是封顶不是压缩；
3. 提示**没被藏起来**：`hint.text()` 仍是完整那一条，tooltip 与无障碍名各有一份全文
   （省略只发生在"画出来"这一步，不是把文本换掉）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.memory import (  # noqa: E402
    AUTOMATIC_PROMOTION_REJECT_NOTICE,
    CREDENTIAL_REJECT_NOTICE,
)
from pet.chat.composer_hint import RESTING_HINT  # noqa: E402
from pet.chat.widgets import ChatComposer  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 输入区最小宽的上限（用户可见判据：再宽就把发送按钮挤出视口）。
MAX_MIN_WIDTH = 320

#: 长提示相对默认那句允许多要的像素（0 = 完全不长；留 8px 给字体度量的取整）。
CAP_SLACK = 8

#: 真实链上最长的那条：两条拒绝文案拼成一句（`_pin_bubble` 用 `；` 拼问题列表）。
LONG_NOTICE = f"{CREDENTIAL_REJECT_NOTICE}；{AUTOMATIC_PROMOTION_REJECT_NOTICE}"


def _composer() -> ChatComposer:
    composer = ChatComposer()
    composer.resize(560, 200)
    composer.show()
    QApplication.processEvents()
    return composer


def test_long_notice_does_not_widen_the_composer() -> None:
    assert len(LONG_NOTICE) >= 70, len(LONG_NOTICE)  # "长"是可数的，不是形容词
    composer = _composer()
    base = composer.minimumSizeHint().width()
    composer._flash_notice(LONG_NOTICE)
    QApplication.processEvents()
    after = composer.minimumSizeHint().width()
    assert after <= MAX_MIN_WIDTH, (base, after)
    assert after - base <= CAP_SLACK, (base, after)


def test_long_notice_text_is_still_complete() -> None:
    composer = _composer()
    composer._flash_notice(LONG_NOTICE)
    QApplication.processEvents()
    hint = composer.hint
    assert hint.text() == LONG_NOTICE
    assert LONG_NOTICE in hint.toolTip()
    assert LONG_NOTICE in hint.accessibleName()


def test_resting_hint_is_never_elided() -> None:
    """上限不许小于默认那句：默认状态下这一行不该出现省略号（封顶不是压缩）。"""
    composer = _composer()
    hint = composer.hint
    assert hint.text() == RESTING_HINT
    assert hint.fontMetrics().horizontalAdvance(hint.text()) <= hint.hint_width_cap()
    assert hint.toolTip() == ""  # 默认状态没有第二句话
