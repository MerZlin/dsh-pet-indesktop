# -*- coding: utf-8 -*-
"""总闸：本进程（及其所有库）拉起的子进程**一律不弹控制台窗口**。

为什么要有这个（2026-10-13 机主两次报「弹窗」）：

- 桌宠是 windowed 进程；Windows 下 windowed 父进程起 console 子程序，**默认会弹一个黑窗**；
- 各处的 ``subprocess.run/Popen`` 一句句加 ``CREATE_NO_WINDOW`` 总会漏（实测漏在 webm 解码链、
  TTS 变调链），而且要依赖每个库自觉（``imageio_ffmpeg`` 内部也自己处理，但形同虚设）；
- 机主对"又弹一个窗口"是**明文红线**，所以做成**进程级护栏**：导入即给 ``subprocess.Popen``
  打上默认 ``creationflags``，任何调用点（含第三方库内部）都覆盖到。

移植自 PR #265，并补了三条上游没有的判断（每条都由 ``tests/test_no_console.py`` 钉住）：

1. **位置参数**：``creationflags`` 是 ``Popen.__init__`` 的第 14 个参数，可以按位置传。只看
   ``kwargs`` 的写法遇到位置写法会既留下位置值又塞一个关键字值，真实 ``Popen`` 立刻
   ``TypeError: got multiple values for argument 'creationflags'``——护栏把一次本来正常的
   启动变成崩溃。这里按 ``inspect`` 推导的槽位把新 flags 合并进那个位置。
2. **显式要另一种控制台时不改写**：``DETACHED_PROCESS``（仓库里就有：``pet/updater.py::
   start_installer`` 拉起安装器，必须脱离本进程的控制台与进程组）与 ``CREATE_NEW_CONSOLE``
   都属于这一类。MSDN 原文：``CREATE_NO_WINDOW`` "is ignored if ... used with either the
   DETACHED_PROCESS or CREATE_NEW_CONSOLE flag"——叠加既无效，又抹掉调用方的意图。仓库内
   目前**没有**任何调用点要求可见控制台。
3. **系统错误对话框**（上游没有）：控制台窗口只是"弹窗"的一半。子进程缺 DLL／硬崩时 Windows
   弹的是**系统模态对话框**（"应用程序无法正常启动 (0xc000007b)"、"已停止工作"），
   ``creationflags`` 完全拦不住它。进程错误模式会被子进程继承，所以一处 ``SetErrorMode``
   就罩住整条子进程链（仓库内没有任何调用点传 ``CREATE_DEFAULT_ERROR_MODE``，不会把继承
   值重置掉）。代价是**本进程自己崩了也不再弹"已停止工作"**——崩溃照旧写日志，红线优先。

不碰的两种情况：已经显式要求另一种控制台（见第 2 条）；非 Windows。
"""

from __future__ import annotations

import ctypes
import functools
import inspect
import subprocess
from . import platform_facts

#: 致命错误不弹框（SEM_FAILCRITICALERRORS）、GP 错误不弹"已停止工作"（SEM_NOGPFAULTERRORBOX）。
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOGPFAULTERRORBOX = 0x0002
_ERROR_MODE = SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX

#: 调用方显式要另一种控制台——一律不改写（见模块 docstring 第 2 条）。
_RESPECT_EXPLICIT = (
    int(getattr(subprocess, "DETACHED_PROCESS", 0))
    | int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
)

_INSTALLED = False

#: ``creationflags`` 的位置槽缓存：这是 **CPython ``Popen`` 的属性**，不随「当前 Popen.__init__
#: 绑的是谁」而变。缓存住它，重新安装（reload、或本仓库测试里先替换 Popen.__init__ 再
#: install 的写法）才不会退化成「只会看关键字」——那会重新制造 got multiple values。
_SLOT: int | None = None


def _creationflags_slot(func=None) -> int | None:
    """``creationflags`` 在 ``Popen(*args)`` 里的位置槽；取不到返回 None（退回只看关键字）。

    沿 ``__wrapped__`` 往下走：护栏自己包过一层之后再想问签名，问到的只是包装器。
    """
    target = subprocess.Popen.__init__ if func is None else func
    for _ in range(8):
        try:
            return inspect.getfullargspec(target).args.index("creationflags") - 1
        except (AttributeError, TypeError, ValueError):
            target = getattr(target, "__wrapped__", None)
            if target is None:
                break
    return None


def _suppress_error_dialogs() -> bool:
    """进程级错误模式总闸（子进程继承）。返回是否已设置。

    ``SetErrorMode`` 而不是 ``SetThreadErrorMode``：后者只作用于当前线程，而子进程继承的是
    进程默认值，任一线程都可能拉起子进程。
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_error_mode = kernel32.GetErrorMode
        set_error_mode = kernel32.SetErrorMode
    except (AttributeError, OSError):
        return False
    get_error_mode.restype = ctypes.c_uint
    set_error_mode.argtypes = [ctypes.c_uint]
    set_error_mode.restype = ctypes.c_uint
    set_error_mode(int(get_error_mode()) | _ERROR_MODE)
    return True


def install() -> bool:
    """打上护栏；重复调用无副作用。返回「护栏是否在生效」（非 Windows 恒为 False）。"""
    global _INSTALLED, _SLOT
    if not platform_facts.is_windows():
        return False
    if _INSTALLED:
        return True
    no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _suppress_error_dialogs()
    if not no_window:
        return False
    original = subprocess.Popen.__init__
    if getattr(original, "_dsh_no_console", False):  # 已经包过（reload / 双份 import）
        _INSTALLED = True
        return True
    if _SLOT is None:
        _SLOT = _creationflags_slot(original)
    slot = _SLOT

    def patched(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        positional = slot is not None and len(args) > slot
        flags = int((args[slot] if positional else kwargs.get("creationflags")) or 0)
        if not flags & _RESPECT_EXPLICIT:
            merged = flags | no_window
            if positional:
                args = args[:slot] + (merged,) + args[slot + 1:]
            else:
                kwargs["creationflags"] = merged
        return original(self, *args, **kwargs)

    # 包一层也要保住 ``Popen.__init__`` 的可内省性：``inspect.signature`` 沿
    # ``__wrapped__`` 仍看到真实签名（``unittest.mock.create_autospec`` 之类靠它）。
    functools.update_wrapper(patched, original)
    patched._dsh_no_console = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = patched  # type: ignore[method-assign]
    _INSTALLED = True
    return True


install()
