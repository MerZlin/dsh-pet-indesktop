# -*- coding: utf-8 -*-
"""平台事实的唯一真源：**本进程跑在哪个桌面平台上**。

一个事实、一个模块、三个函数。审计（``tidiness-product.md`` §F5）数到同一件事
有 8 份模块级常量 + 175 处内联判断 / 81 个文件 / 4 种写法，而每份常量各自被
自己的测试打桩 —— 「补丁一个不影响另一个」，于是"mac 分支的用例通过"并不代表
另一个模块真走了 mac 分支。这里把事实收成一处，补丁也只有一处：

    monkeypatch.setattr(pet.platform_facts, "is_macos", lambda: True)

**为什么是函数而不是常量。** 常量在 import 期求值，每多一个 import 就多一份
快照，测试要改变量就得逐模块 ``setattr``，而那份快照还可能被别的模块先读走。
函数是**调用期**判定，所以「我是哪个平台」这件事永远只有一处回答，且回答可被打桩。

**为什么不加缓存（``functools.lru_cache`` / 模块内 bool）。** 包一层缓存会让上面
那行补丁在首次调用后失效 —— 那正是本模块要消灭的缺陷，因此也是 P2-16 的拒收
条件。单次调用只是一次字符串比较（几十纳秒），热路径不需要缓存；将来若真的需要，
缓存必须留在**调用方**，且补丁 seam 仍留在函数层。

**三个判据与原先两份写法逐位等价。** 原先 Windows 侧有两种写法：``sys.platform
== "win32"`` 与 ``os.name == "nt"``。CPython 只在 win32 上给出 ``os.name == "nt"``
（macOS / Linux 都是 ``"posix"``），两者在所有受支持平台上同真同假，因此并成
``is_windows()`` 不改变任何平台行为。macOS 侧统一为 ``sys.platform == "darwin"``，
Linux 侧统一为 ``sys.platform.startswith("linux")``（含 ``linux2`` 这类旧前缀）。

**调用点一律按模块属性取。** 写 ``from . import platform_facts`` +
``platform_facts.is_windows()``；**不要** ``from .platform_facts import is_windows``
—— 后者在 import 期把函数对象绑进本模块命名空间，补丁 ``pet.platform_facts.is_windows``
传不进已经绑过名字的模块，又会退回"补丁一个不影响另一个"。
"""

from __future__ import annotations

import sys

__all__ = ["is_linux", "is_macos", "is_windows"]


def is_windows() -> bool:
    """本进程是否运行在 Windows 上。"""
    return sys.platform == "win32"


def is_macos() -> bool:
    """本进程是否运行在 macOS 上。"""
    return sys.platform == "darwin"


def is_linux() -> bool:
    """本进程是否运行在 Linux 上（含 ``linux2`` 这类前缀变体）。"""
    return sys.platform.startswith("linux")
