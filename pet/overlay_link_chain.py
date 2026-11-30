# -*- coding: utf-8 -*-
"""联动动作链接续（``shell._link_next_provider`` 的驱动器端）。

## 为什么在这里而不是 ``overlay_shell.py``

这段逻辑原本是 ``overlay_shell.py`` 里的一个 39 行私有类。它是**驱动器 extras**
（每 tick 观测「一次性动作结束」的下降边沿），只通过五个既有接缝与壳对话：

``_link_anim_busy()`` / ``_pending_link_anim`` / ``_play_pending_link_anim()`` /
``_on_click_anim_finished()`` / ``_link_next_provider``。

也就是说它不持有任何状态、不碰 Qt、不碰配置——属于「presentation 的联动动作链」
这条职责，而不是「合成窗骨架」这条职责。骨架文件带着**零余量**的行预算
（``tests/test_architecture.py::OVERLAY_SHELL_PY_LINE_BUDGET``），而同一处还要
给接缝加优先级；先把这段搬出来，行才够（先减后加，2026-10-31 P4）。

## 语义一个字都没改

构造函数仍然收一个 ``shell``，``tick`` 仍然只在「忙着 → 不忙」那一帧做三件事：
黄金回旋 armed 模式接续、消费待播、向 provider 要下一个联动动作（顺序同 legacy
``_on_anim_ended``）。零新线程、每 tick 一次 ``state_of`` 查询（字典取值）。
"""

from __future__ import annotations

import logging


class _LinkAnimChain:
    """联动动作链接续（``window.py _on_anim_ended`` → ``_link_next_provider`` 等价物）。

    PetWindow 靠动画结束回调接续联动动作；sprite 世界的行为控制器没有结束
    回调面（``sprite_behavior`` 不在本刀范围），改由驱动器 extras 每 tick
    观测「一次性动作结束」的下降边沿，等价地接续待播动作/下一个联动动作。
    零新线程、每 tick 一次 ``state_of`` 查询（字典取值）。
    """

    def __init__(self, shell) -> None:
        self._shell = shell
        self._was_busy = False

    def tick(self, sprites, dt: float) -> None:
        shell = self._shell
        busy = shell._link_anim_busy()
        was_busy, self._was_busy = self._was_busy, busy
        if busy or not was_busy:
            return
        # 一次性状态（动作/点击/移动）刚播完：黄金回旋 armed 模式在此接续
        # （旧机 _on_anim_ended → _effects_on_click_anim_finished，``window.py::PetWindow._on_anim_ended``）
        shell._on_click_anim_finished()
        # 待播优先，否则向 provider 要下一个
        # （顺序同 legacy _on_anim_ended：先消费待播，再问联动链）
        if shell._pending_link_anim:
            shell._play_pending_link_anim()
            return
        provider = shell._link_next_provider
        if not callable(provider):
            return
        try:
            nxt = provider()
        except Exception:
            logging.debug("overlay: 联动动作链取下一个动作失败", exc_info=True)
            return
        if nxt:
            shell.request_link_anim(str(nxt))
