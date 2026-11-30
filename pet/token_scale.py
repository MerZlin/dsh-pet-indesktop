# -*- coding: utf-8 -*-
"""token 数字在界面上怎么写：**唯一一把尺**（2026-11-23 用户口径）。

为什么单独一个模块：这把尺要同时给助手 UI（`pet/assistant/`）和引擎侧的用户可见报错
（`pet/chat/providers.py`）用。放在 `pet/assistant/harness_usage.py` 里时，引擎层为了
一个数字去 import UI 模块是把依赖方向倒过来；定义搬到这里、由 `harness_usage` 再导出，
既保住"只有一处定义"，又不逼谁跨层。

三条规矩：

* 紧凑写法只**给显示用**，底层整数一个字节都不动；
* 性质（实测/估算/未知）由调用方另外说，绝不靠这里的小数位表达；
* 千分位（`thousands`）**只给内部账、证据与断言**，不上屏。
"""
from __future__ import annotations

from typing import Any

#: 紧凑 token 尺的进位上界（十进制；`k` / `M` / `B` 各一档）。
_COMPACT_UNITS = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k"))


def _compact_number(ratio: float) -> str:
    """一个比值怎么写成紧凑数字：``<10`` 留一位小数（去掉 ``.0``），否则取整。

    为什么这样分：``1.2k`` / ``1.5M`` 需要那位小数才不丢量级感，而 ``514.1k`` 那种
    写法既长又假精确——用户要的是 ``514k``（例子就在需求里）。
    """
    if ratio < 10:
        text = f"{ratio:.1f}"
        return text[:-2] if text.endswith(".0") else text
    return str(int(round(ratio)))


def compact_tokens(value: Any) -> str:
    """token 数的**紧凑写法**：``514092`` → ``"514k"``，``1200000`` → ``"1.2M"``。

    这一把尺是**只给显示用**的，底层整数一个字节都不动；性质（实测/估算/未知）由调用方
    另外说，绝不靠这里的小数位表达。四条规矩：

    * 十进制进位：``1000`` → ``1k``、``1_000_000`` → ``1M``（不是 1024）；
    * ``< 1000`` 用整数原样（``999`` 就是 ``999``，不进位成 ``1k``）；
    * 只在**必要**时保留一位小数，``1.0k`` 这种无意义的 ``.0`` 一律去掉；
    * 四舍五入到 ``999.95k`` 及以上时进位成 ``M``——屏上不出现 ``1000k`` 这种写法。

    读不到（``None``）写「未知」；负数按 0（token 不会是负数，出现就是上游脏值）。
    """
    if value is None:
        return "未知"
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "未知"
    if number <= 0:
        return "0"
    for index, (scale, unit) in enumerate(_COMPACT_UNITS):
        if number < scale:
            continue
        text = _compact_number(number / scale)
        if text == "1000" and index > 0:
            # 999.5k 四舍五入到 1000 的那一档：换到上一级单位（屏上不出现 1000k）
            bigger_scale, bigger_unit = _COMPACT_UNITS[index - 1]
            return f"{_compact_number(number / bigger_scale)}{bigger_unit}"
        return f"{text}{unit}"
    return str(number)


def compact_pair(used: Any, window: Any, *, separator: str = " / ") -> str:
    """``已用 / 窗口`` 那一段（两格同一把尺）：``"1.2k / 131k"``。"""
    return f"{compact_tokens(used)}{separator}{compact_tokens(window)}"


def thousands(value: int) -> str:
    """``12345`` → ``"12,345"`` —— **只给内部账/证据与断言**，不再上屏。

    2026-11-23 用户二次纠正：所有界面数字（含详情/tooltip/自动识别/鱼群/额度裁剪）
    都用 `compact_tokens`；千分位长整数只出现在原始证据（`usage.query` 返回值、
    审计文件、导出）。
    """
    return f"{int(value):,}"
