# -*- coding: utf-8 -*-
"""测试专用故障点（SPEC §4.1：注入点走测试 seam，产品代码里不留「失败开关」）。

设计约束，逐条对应 spec 的要求：

- **只有 `PET_EXEC_TEST_HOOKS=1` 时才可能生效**：进程环境里没有这个标志时，
  :func:`hit` 只做一次 `os.environ.get` 就返回，注册进来的钩子一律不执行，因此
  产品运行时这条闸门是「关着的」，不存在从配置/模型侧打开它的路径（环境变量只能
  在启动进程前设置）。
- **钩子挂在具名卡点上**：协调器与执行器在关键位置调用 :func:`hit`（原子段之前、
  提交临界区内的最终检查前后、Resume 之后……）。卡点名字是常量，测试按名字注册。
- **钩子签名极窄**：`hook() -> None`。需要与测试握手的卡点用 `threading.Event`
  在钩子内部阻塞——测试自己控制什么时候放行，产品代码不知道任何时序假设。
- 不注册任何钩子 = 完全无行为；注册了但标志没开 = 也不执行（测试夹具统一在
  `conftest` 级别设标志，避免「忘了开标志所以用例恒绿」的假绿）。

卡点名（本阶段用到的全集，集中在这里定义，避免字符串拼写漂移）：

======================  ==================================================
``pause_before_commit`` 原子段内、进入提交临界区之前（T11a/T11b、U3-A、U11e）
``pause_in_commit_before_check``  提交临界区内、最终检查之前（U11d 卡点一）
``pause_in_commit_after_check``   最终检查通过之后、``ResumeThread`` 之前（U11d 卡点二）
``committed``           提交临界区退出之后（U3-B「启动先赢」的信号源）
``before_wait``         进入 ``ExecutionHandle.wait()`` 之前
======================  ==================================================
"""

from __future__ import annotations

import os
import threading
from typing import Callable

__all__ = [
    "ENV_FLAG",
    "HOOK_BEFORE_WAIT",
    "HOOK_BEFORE_COMMIT_PAUSE",
    "HOOK_COMMITTED",
    "HOOK_IN_COMMIT_AFTER_CHECK",
    "HOOK_IN_COMMIT_BEFORE_CHECK",
    "clear",
    "enabled",
    "hit",
    "register",
]

ENV_FLAG = "PET_EXEC_TEST_HOOKS"

HOOK_BEFORE_COMMIT_PAUSE = "pause_before_commit"
HOOK_IN_COMMIT_BEFORE_CHECK = "pause_in_commit_before_check"
HOOK_IN_COMMIT_AFTER_CHECK = "pause_in_commit_after_check"
HOOK_COMMITTED = "committed"
HOOK_BEFORE_WAIT = "before_wait"

_hooks: dict[str, list[Callable[[], None]]] = {}
_registry_lock = threading.Lock()


def enabled() -> bool:
    """本进程是否允许执行故障钩子（每次现读环境变量，避免缓存导致测试夹具失效）。"""
    return os.environ.get(ENV_FLAG) == "1"


def register(name: str, hook: Callable[[], None]) -> Callable[[], None]:
    """注册一个卡点钩子；返回「注销」函数（测试 `finally` 里调用，避免跨用例泄漏）。"""
    if not callable(hook):
        raise TypeError("hook 必须可调用")
    with _registry_lock:
        _hooks.setdefault(name, []).append(hook)

    def _unregister() -> None:
        with _registry_lock:
            entries = _hooks.get(name)
            if not entries:
                return
            try:
                entries.remove(hook)
            except ValueError:
                return
            if not entries:
                _hooks.pop(name, None)

    return _unregister


def clear() -> None:
    """清空全部钩子（测试清理用）。"""
    with _registry_lock:
        _hooks.clear()


def hit(name: str) -> None:
    """执行卡点上的钩子。标志未开或没人注册 → 立即返回（产品路径的唯一开销）。"""
    if os.environ.get(ENV_FLAG) != "1":
        return
    with _registry_lock:
        entries = tuple(_hooks.get(name, ()))
    for hook in entries:
        hook()
