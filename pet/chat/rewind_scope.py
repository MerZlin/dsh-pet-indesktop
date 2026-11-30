# -*- coding: utf-8 -*-
"""线程内的「回退快照边界」：写盘原语据此在**落盘前后**各问一次。

**为什么是一个独立的小模块**：真正动用户文件的函数都在 ``pet/chat/agent_write``
（``_write_file`` / ``_commit_new_file`` / ``_drop_published_target`` /
``_restore_backup`` / ``fs_move`` 的删源），而它们的调用方散在 ``agent_write``、
``fs_directory_ops``、``ooxml_edit``、``pdf_document`` 四个模块里。把 sink 一路当参数
传下去要改十几处签名，而且**新增一条写路径时最容易漏传**——漏传就是"这一类改动撤不
回来"，而且没有任何报错。

所以边界放在**工具调用**这一层：``ToolRegistry.run_stream`` 在执行 handler 之前
:func:`scope` 一次，handler 返回后退出。写盘原语只问 :func:`current`，不认调用者。
好处是"新工具只要最终走到那些原语，就自动被捕获"；代价是它是一份**线程内**的隐式
状态——所以：

* 作用域**只在一层工具调用的时间里**存在，退出即恢复上一个值（支持嵌套：测试或将来
  的批处理会套多层）；
* 只在**同一个线程**里可见（工具跑在生成线程；GUI 线程永远读到 ``None``）；
* ``None`` = 没有边界 = 一条快照都不留（调度器直接调 ``write_tools`` 的那条装配面
  就是这样，行为与没有本模块时逐字节相同）。

**它不拥有任何快照语义**：``sink`` 是什么由注入方决定（助手侧是
``pet.assistant.turn_rewind.TurnRewind``），本模块只搬运。sink 只需要两个方法
``capture(paths)`` / ``settle(paths=None, close=False)``，而且**失败必须自己吞掉**：
这里再兜一层 ``Exception``，因为"快照写不出来"绝不能变成"文件写不出来"。
"""

from __future__ import annotations

import contextlib
import logging
import threading

log = logging.getLogger(__name__)

_STATE = threading.local()


def current():
    """本线程当前生效的快照 sink；没有边界就是 ``None``。"""
    return getattr(_STATE, "sink", None)


def active() -> bool:
    """现在有没有边界（写盘原语据此走**零额外代码**的快路径）。"""
    return getattr(_STATE, "sink", None) is not None


@contextlib.contextmanager
def scope(sink):
    """在这个 with 里把 ``sink`` 设为当前快照边界（``None`` = 显式关掉）。

    退出时恢复**进入之前**的那一个（不是清成 ``None``）：嵌套作用域不会把外层边界
    顺手拆掉。
    """
    previous = getattr(_STATE, "sink", None)
    _STATE.sink = sink
    try:
        yield sink
    finally:
        _STATE.sink = previous


def capture(paths) -> None:
    """让当前边界给 ``paths`` 拍改前副本；没有边界 / 边界坏了都什么都不做。"""
    sink = current()
    if sink is None:
        return
    try:
        sink.capture(list(paths or ()))
    except Exception:  # noqa: BLE001 - 快照是旁路：它坏了不许影响写文件
        log.warning("回合快照捕获失败（这一条改动不可回退）", exc_info=True)


def settle(paths=None, *, close: bool = False) -> None:
    """让当前边界记下 ``paths`` 的改后状态；同样绝不抛。"""
    sink = current()
    if sink is None:
        return
    try:
        sink.settle(None if paths is None else list(paths),
                    close=bool(close))
    except Exception:  # noqa: BLE001 - 同上：收口失败只影响"能不能撤"
        log.warning("回合快照收口失败（这一轮可能不可回退）", exc_info=True)


__all__ = ["active", "capture", "current", "scope", "settle"]
