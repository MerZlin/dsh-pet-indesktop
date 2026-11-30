# -*- coding: utf-8 -*-
"""输入区底部那行提示：宽度有上限，画不下就省略，全文在两处都留得住（台账 F4 / H0-W66）。

## 为什么要单独一个控件

`ChatComposer._flash_notice()` 把**整条**被拒原因写进这一行，而 `QLabel` 既不换行也不
省略 ⇒ 一句话有多少字它就要多宽。实测：73 个字的真实拒绝文案把
`ChatComposer.minimumSizeHint().width()` 从 **269px** 顶到 **965px**，发送按钮跟着被挤出
视口。这一行说的是客套话与被拒原因，宽度服从布局，不是反过来。

## 判据（数字写死在用例里，不靠"看起来还行"）

* 上限 = **默认那句的自然宽**（同一个字体算出来，换 DPI / 字体自动跟随），所以默认状态
  下这一行的宽度一位不变；长提示最多也只能要这么多；
* 超出部分只影响"画出来"：`text()` 仍是全文，`toolTip()` 与 `accessibleName()` 各有一份
  ⇒ 看得见的短与取得到的长不冲突（把文本换成省略后的串就等于把原因藏了）；
* 省略发生在 `paintEvent`，颜色取控件自己的 palette（QSS 的 `color:` 落在这里），
  所以与不省略时同一个色。

## 为什么独立成模块而不是留在 `chat/widgets.py`

`chat/widgets.py` 有 2803 行的骨架预算（`tests/test_architecture.py` 的 C 线），而那条
预算的规矩明写「新职责先拆进职责模块，不许压行/合并语句」。一个"按宽度封顶 + 自己画
省略号"的控件就是一条独立职责，所以住在这里；面板骨架只留一行 import 与一次替换。
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel

#: 输入区底部那句**安安静静**的提示；也是这一行宽度的参照（它永远不向布局多要）。
RESTING_HINT = "内容会保存到当前角色的本地会话"


class ComposerHint(QLabel):
    """输入区底部那行提示（默认是「内容会保存到当前角色的本地会话」）。"""

    def __init__(self, text: str = RESTING_HINT, parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName(text)

    # ---- 写法：屏上（省略画）/ 悬停 / 无障碍名——后两处永远给全文 -------------
    def show_notice(self, text: str) -> None:
        """贴一条提示（可能是很长的被拒原因）：正文不动，只在画的时候省略。"""
        self.setText(text)
        self.setToolTip("" if text == RESTING_HINT else text)
        self.setAccessibleName(text)

    def reset_notice(self) -> None:
        """恢复默认那句（5 秒定时器到点）。"""
        self.show_notice(RESTING_HINT)

    # ---- 宽度 ---------------------------------------------------------------
    def hint_width_cap(self) -> int:
        """这一行最多向布局要多少宽（= 默认那句的自然宽 + 内边距 + 取整余量）。"""
        margins = self.contentsMargins()
        return (self.fontMetrics().horizontalAdvance(RESTING_HINT)
                + margins.left() + margins.right() + 6)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 命名
        return self._capped(super().sizeHint())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt 命名
        return self._capped(super().minimumSizeHint())

    def _capped(self, size: QSize) -> QSize:
        return QSize(min(size.width(), self.hint_width_cap()), size.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 自己画、而不是把 `setText()` 换成省略后的串：`text()` 必须是全文（可取出）。
        # 颜色走控件自己的 palette（QSS 的 `color:` 落在这里），与不省略时同一个色。
        painter = QPainter(self)
        metrics = self.fontMetrics()
        rect = self.contentsRect()
        text = metrics.elidedText(
            self.text(), Qt.TextElideMode.ElideRight, max(0, rect.width()))
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(rect, int(self.alignment()), text)
        painter.end()
