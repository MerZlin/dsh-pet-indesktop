# -*- coding: utf-8 -*-
"""气泡独立鼠标穿透（issue #367）的**注入缝**：配置 → 气泡控件。

为什么单独一个模块：两个宿主（``pet/window.py`` 的 legacy 单窗、``pet/overlay_shell.py``
的单合成窗）各管"这是哪只气泡"，而下发口径只该有一份——默认值、``getattr`` 守卫、
异常降级写在两处必然分叉（一处忘了守卫就把所有测试替身打红，一处忘了兜异常就让
一次注入失败打断上屏）。本模块只做这一件事，宿主只负责"抬哪只气泡"。

分工边界（刻意划死，别再往里加东西）：

- **平台实现**在 ``pet/speech_bubble.py``（``PetSpeechBubble.set_click_through`` →
  ``pet/platform_win._set_windows_click_through`` 的 ``WS_EX_TRANSPARENT``）；
- **本模块**：零 Qt、零系统调用、零线程、零定时器，只做"读一档 + 调一次 setter"；
- 配置键是**全局**键（窗口级能力只有一份真值，不进 ``PER_PET_SETTING_KEYS``）。

默认关 = 与本项存在之前**逐调用一致**：``wanted()`` 读不到键就是 ``False``，
气泡那边 ``set_click_through(False)`` 与当前状态相同 ⇒ 一次系统调用都不发生。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT", "KEY", "apply_to_bubble", "wanted"]

#: 配置键（也是设置页行键：``settingRow_bubble_click_through``）。
KEY = "bubble_click_through"

#: 出厂默认（= ``Config._initial_data`` 的那一份；这里只是读端的兜底，不是第二真值）。
DEFAULT = False


def wanted(source) -> bool:
    """从一份配置面读出想要的那一档；缺键/脏值/读不到一律按默认关。

    ``source`` 可以是真 ``Config``、``SlotRoutedConfig``、``_SpriteConfig`` 或任何有
    ``get`` 的对象；``None`` = 没有任何配置面（按默认）。
    """
    if source is None:
        return DEFAULT
    try:
        return bool(source.get(KEY, DEFAULT))
    except (AttributeError, TypeError, ValueError):
        logger.debug("气泡穿透：配置读取失败，按默认关处理", exc_info=True)
        return DEFAULT


def apply_to_bubble(bubble, source=None) -> bool:
    """把配置那一档下发到**一只**气泡，返回是否真的调到了 setter。

    ``getattr`` 守卫与同族注入（``set_text_scale``）同规：测试替身气泡不实现
    ``set_click_through`` 时静默跳过。异常只落 debug —— 气泡穿透是体验加固，
    不许反过来打断上屏（气泡失败从不阻断主链路）。
    """
    setter = getattr(bubble, "set_click_through", None)
    if not callable(setter):
        return False
    try:
        setter(wanted(source))
    except Exception:
        logger.debug("气泡穿透注入失败", exc_info=True)
        return False
    return True
