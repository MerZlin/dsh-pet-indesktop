# -*- coding: utf-8 -*-
"""把「命中的那一条消息」滚进视野：跟着会话布局的**真实结算信号**再定位。

`QScrollArea.ensureWidgetVisible` 读的是**当下**的几何。会话刚切过去时它读到的是
中间态（`tests/test_assistant_journey_45.py` 用探针把时序量了出来）：

```
190.3ms  rangeChanged(0, 2928)   # 载入 40 格气泡，内容 3454px，贴底到 2928
193ms    open_search_hit → ensureWidgetVisible(命中格, 0, 24)  ⇒ 命中格 y=24（看着没问题）
210.0ms  rangeChanged(0, 2088)   # 气泡按新宽度重算高度，内容缩到 2614px
         value 仍是 406，命中格掉到 y=-76（视口上沿之外），之后没有任何一次纠正
```

所以定位不能"调一次算完"：目标记下来之后，`rangeChanged` 每变一次就按新几何再算
一次，直到布局安静下来。窗口按**时间**计而不是按事件循环轮次计——实测两次结算只隔
16ms，按 `processEvents()` 次数算会在第二次结算之前就收工（这正是旧实现的失败形态）。

两条边界：一次定位最多跟 `WINDOW_MS`；两次结算之间静默超过 `SETTLE_MS` 说明布局已经
稳定（此刻用户再往上翻就应该留住他的滚动，不能被一次迟到的重算拽回去）。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QElapsedTimer, QObject

log = logging.getLogger(__name__)

#: 两次结算之间的静默上限：超过它说明布局已经稳定，不再重算。
SETTLE_MS = 500
#: 从这次定位算起，最多跟这么久（布局反复抖也不能无限接管滚动）。
WINDOW_MS = 3000
#: 目标格与视口上下边至少留这么多像素（沿用旧实现给的那 24px 呼吸）。
MARGIN = 24


class MessageReveal(QObject):
    """一个滚动区上的「定位到第 N 格」：一次定位，跟着结算信号反复重算。"""

    def __init__(self, scroll, parent=None):
        super().__init__(parent)
        self._scroll = scroll
        self._target = None
        self._window = QElapsedTimer()
        self._quiet = QElapsedTimer()
        self._window.invalidate()
        self._quiet.invalidate()
        scroll.verticalScrollBar().rangeChanged.connect(self._on_range_changed)

    def reveal(self, bubbles, index) -> None:
        """滚到 `bubbles[index]`（越界夹取；没有气泡就什么都不做，不抛）。"""
        bubbles = list(bubbles or ())
        if not bubbles:
            return
        position = max(0, min(int(index), len(bubbles) - 1))
        self._target = bubbles[position]
        self._window.restart()
        self._quiet.restart()
        self._apply()

    def _on_range_changed(self, _minimum: int, _maximum: int) -> None:
        """内容高度真的变了（= 布局结算了一步）：还在窗口内就按新几何再定位一次。"""
        if self._target is None:
            return
        if self._window.elapsed() > WINDOW_MS or self._quiet.elapsed() > SETTLE_MS:
            self._target = None
            return
        self._quiet.restart()
        self._apply()

    def _apply(self) -> None:
        target = self._target
        if target is None:
            return
        try:
            self._scroll.ensureWidgetVisible(target, 0, MARGIN)
        except Exception:  # noqa: BLE001 - 定位是旁路，算不出来就别动滚动
            log.debug("命中项定位失败（停在底部）", exc_info=True)
            self._target = None
