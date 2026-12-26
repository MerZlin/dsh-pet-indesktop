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

二次布局不一定改变滚动条 range（上方行变矮、下方等量变高，总高度不变），因此除了
`rangeChanged` 还有一只短间隔的校验定时器：只要目标在定位窗口内掉出视口，就按当前
几何重新定位。静默超过 `SETTLE_MS` 或总窗口超过 `WINDOW_MS` 即收手；用户自己滚动
（`actionTriggered`）立即让位——这条定位只负责把命中格送进视口，不抢用户的滚动。

两条边界：一次定位最多跟 `WINDOW_MS`；两次结算之间静默超过 `SETTLE_MS` 说明布局已经
稳定（此刻用户再往上翻就应该留住他的滚动，不能被一次迟到的重算拽回去）。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QElapsedTimer, QObject, QPoint, QRect, QTimer

log = logging.getLogger(__name__)

#: 两次结算之间的静默上限：超过它说明布局已经稳定，不再重算。
SETTLE_MS = 500
#: 从这次定位算起，最多跟这么久（布局反复抖也不能无限接管滚动）。
WINDOW_MS = 3000
#: 目标格与视口上下边至少留这么多像素（沿用旧实现给的那 24px 呼吸）。
MARGIN = 24
#: 二次布局校验间隔（毫秒）：不带动画，只确认目标还在视口里。
CHECK_MS = 25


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
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_MS)
        self._timer.timeout.connect(self._on_check)
        scroll.verticalScrollBar().rangeChanged.connect(self._on_range_changed)
        scroll.verticalScrollBar().actionTriggered.connect(self._release)

    def reveal(self, bubbles, index) -> None:
        """按 Harness 消息 ID 或本地会话序号定位气泡。"""
        bubbles = list(bubbles or ())
        if not bubbles:
            return
        if isinstance(index, str):
            self._target = next((bubble for bubble in bubbles
                                 if bubble.property("harnessMessageId") == index), None)
        else:
            position = max(0, min(int(index), len(bubbles) - 1))
            self._target = bubbles[position]
        self._window.restart()
        self._quiet.restart()
        if self._target is None:
            self._timer.stop()
            return
        self._timer.start()
        self._apply()

    def _release(self, *_args) -> None:
        """用户手势或定位收尾：交还滚动控制权。"""
        self._target = None
        self._timer.stop()

    def _expired(self) -> bool:
        return self._window.elapsed() > WINDOW_MS or self._quiet.elapsed() > SETTLE_MS

    def _on_range_changed(self, _minimum: int, _maximum: int) -> None:
        """内容高度真的变了（= 布局结算了一步）：还在窗口内就按新几何再定位一次。"""
        if self._target is None:
            return
        if self._expired():
            self._release()
            return
        self._quiet.restart()
        self._apply()

    def _on_check(self) -> None:
        """总高度不变、只有内部几何变的二次布局：目标掉出视口就重新送入。"""
        target = self._target
        if target is None:
            self._timer.stop()
            return
        if not self._is_valid(target):
            self._release()
            return
        if self._expired():
            self._release()
            return
        if self._in_viewport(target):
            return
        self._quiet.restart()
        self._apply()

    def _is_valid(self, target) -> bool:
        try:
            from shiboken6 import isValid

            return bool(isValid(target))
        except Exception:  # noqa: BLE001
            return True

    def _in_viewport(self, target) -> bool:
        try:
            viewport = self._scroll.viewport()
            if viewport is None or viewport.width() <= 0 or viewport.height() <= 0:
                return False
            top_left = target.mapTo(viewport, QPoint(0, 0))
            return viewport.rect().intersects(QRect(top_left, target.size()))
        except RuntimeError:
            return False

    def _apply(self) -> None:
        target = self._target
        if target is None:
            return
        if not self._is_valid(target):
            self._release()
            return
        try:
            self._scroll.ensureWidgetVisible(target, 0, MARGIN)
        except Exception:  # noqa: BLE001 - 定位是旁路，算不出来就别动滚动
            log.debug("命中项定位失败（停在底部）", exc_info=True)
            self._release()
