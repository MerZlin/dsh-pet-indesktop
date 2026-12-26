# -*- coding: utf-8 -*-
"""子进程控制台窗口总闸（``pet/no_console.py``）的回归。

机主对"又弹一个窗口"是明文红线：这条护栏必须在、必须生效，而且**不许把本来正常的
调用点改坏**。改坏的方式有三种，三条都钉在这里：

1. 显式要另一种控制台（``DETACHED_PROCESS`` / ``CREATE_NEW_CONSOLE``）——MSDN 明写
   ``CREATE_NO_WINDOW`` 与这两者同用时被忽略，叠加只是掩盖调用方意图；
2. ``creationflags`` 当**位置参数**传（``Popen.__init__`` 第 14 位）——只看 ``kwargs``
   的写法会同时留下位置值和关键字值，抛 ``TypeError: got multiple values``；
3. 进程错误模式——子进程缺 DLL / 硬崩时 Windows 弹的是系统模态对话框（不是控制台
   窗口），``creationflags`` 完全拦不住它。

测试写法（别写成测了个寂寞）：必须让护栏**包住我们的记录器**——monkeypatch 掉
``Popen.__init__`` 之后把 ``_INSTALLED`` 复位再 ``install()``，这样"调用方 → 护栏 →
记录器"这条真实链路才被走通；直接断言护栏自己的返回值什么也证明不了。
"""

from __future__ import annotations

import ast
import ctypes
import inspect
import subprocess
import sys
from pathlib import Path

import pytest

from pet import no_console
from pet import platform_facts

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 有控制台窗口问题")

#: ``creationflags`` 在 ``Popen(*args)`` 里的位置槽（相对 ``*args``，从 0 数）。
#: 从真实签名推导而不是硬编码：CPython 往 ``__init__`` 加参数是**往后追加**的，推导出来
#: 的槽位比人写的常量更可信。这里顺带证明护栏**保住了签名可内省性**（``inspect.signature``
#: 沿 ``__wrapped__`` 看到的是真实 ``Popen.__init__``）——只看 ``*args, **kwargs`` 的包装
#: 会让它变空，进而拖坏 ``mock.create_autospec`` 这类调用方。
_FLAGS_SLOT = list(inspect.signature(subprocess.Popen.__init__).parameters).index("creationflags") - 1

#: ``_execute_child(*args)`` 里 ``creationflags`` 的槽位。Windows 上 ``Popen.__init__``
#: **不**把 flags 存成 ``self.creationflags``（POSIX 才存），只按位置往下传——所以要测
#: 「真正交给 CreateProcessW 的值」，就得从这一层的入参里取。
_EXEC_FLAGS_SLOT = list(inspect.signature(subprocess.Popen._execute_child).parameters).index("creationflags") - 1


def _arm(monkeypatch, captured: dict) -> None:
    """把记录器装成 ``Popen.__init__``，再让护栏包住它。"""

    def recorder(self, *args, **kwargs):  # noqa: ANN001
        captured["args"] = args
        captured["kwargs"] = kwargs
        raise RuntimeError("到此为止，不真的起进程")

    monkeypatch.setattr(subprocess.Popen, "__init__", recorder)
    monkeypatch.setattr(no_console, "_INSTALLED", False)
    assert no_console.install() is True


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


# —— ① 护栏本体 ——

def test_app_imports_the_guard() -> None:
    """``pet/app.py`` 必须模块级 import 总闸——那是它在真实应用里唯一的接线点。

    静态检查（不 import ``pet.app``，太重）：这行是 ``# noqa: F401`` 的"未使用导入"，
    最容易被后续清理顺手删掉，而删掉之后功能层测试一条都不会红。
    """
    tree = ast.parse(Path(__file__).resolve().parents[1].joinpath("pet/app.py").read_text("utf-8"))
    imported = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 1
        for alias in node.names
    }
    assert "no_console" in imported, (
        "pet/app.py 丢了 `from . import no_console`：桌宠进程不再给子进程装隐窗护栏"
    )

@WINDOWS_ONLY
def test_install_is_idempotent() -> None:
    """幂等：重复调用不重复包装，且每次都如实回答「护栏在生效」。"""
    assert getattr(no_console, "_INSTALLED") is True      # 导入即生效
    assert no_console.install() is True
    assert no_console.install() is True
    assert getattr(subprocess.Popen.__init__, "_dsh_no_console", False), (
        "install() 之后 Popen.__init__ 必须是带了护栏标记的那一个"
    )
    # 反复 install 也不许套娃：套两层就会把 CREATIONFLAGS 合并算两次。
    wrapper = subprocess.Popen.__init__
    assert no_console.install() is True
    assert subprocess.Popen.__init__ is wrapper
    # 包一层也要保住签名：create_autospec / 各处 introspection 靠它。
    assert "creationflags" in inspect.signature(subprocess.Popen.__init__).parameters


@WINDOWS_ONLY
def test_spawned_process_gets_create_no_window(monkeypatch) -> None:
    """护栏生效后，即使调用方什么都不写，也会带上 CREATE_NO_WINDOW。"""
    captured: dict = {}
    _arm(monkeypatch, captured)
    with pytest.raises(RuntimeError):
        subprocess.Popen(["cmd", "/c", "echo", "hi"])
    flags = int(captured["kwargs"].get("creationflags") or 0)
    assert flags & subprocess.CREATE_NO_WINDOW, (
        "子进程没带 CREATE_NO_WINDOW——就会弹控制台窗口（机主红线）"
    )


@WINDOWS_ONLY
def test_existing_flags_survive_the_guard(monkeypatch) -> None:
    """调用方自己写的 flags 不许被护栏覆盖掉，只许被 OR 上去。"""
    captured: dict = {}
    _arm(monkeypatch, captured)
    with pytest.raises(RuntimeError):
        subprocess.Popen(["cmd"], creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    flags = int(captured["kwargs"].get("creationflags") or 0)
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP, "调用方原有的 flag 被吃掉了"
    assert flags & subprocess.CREATE_NO_WINDOW


# —— ② 故意不该被改写的调用点 ——

@WINDOWS_ONLY
def test_detached_process_is_not_forced_hidden(monkeypatch) -> None:
    """故意脱离控制台的场景（``pet/updater.py::start_installer``）不能被总闸改写。"""
    captured: dict = {}
    _arm(monkeypatch, captured)
    with pytest.raises(RuntimeError):
        subprocess.Popen(["cmd"], creationflags=subprocess.DETACHED_PROCESS)
    flags = int(captured["kwargs"].get("creationflags") or 0)
    assert not flags & subprocess.CREATE_NO_WINDOW, (
        "DETACHED_PROCESS 与 CREATE_NO_WINDOW 互斥，不能被总闸强行叠加"
    )


@WINDOWS_ONLY
def test_explicit_new_console_is_not_forced_hidden(monkeypatch) -> None:
    """显式要一个新控制台（``CREATE_NEW_CONSOLE``）也不改写：MSDN 说两者同用被忽略。"""
    captured: dict = {}
    _arm(monkeypatch, captured)
    with pytest.raises(RuntimeError):
        subprocess.Popen(["cmd"], creationflags=subprocess.CREATE_NEW_CONSOLE)
    flags = int(captured["kwargs"].get("creationflags") or 0)
    assert not flags & subprocess.CREATE_NO_WINDOW


# —— ③ creationflags 走位置参数的老写法 ——

@WINDOWS_ONLY
def test_positional_creationflags_are_merged_not_duplicated(monkeypatch) -> None:
    """``creationflags`` 按位置传时，护栏必须合并进那个位置，不能另塞一个关键字。"""
    positional = (["cmd"], -1, None, None, None, None, None, True, False, None, None, None, None)
    positional = positional[:_FLAGS_SLOT] + (subprocess.CREATE_NEW_PROCESS_GROUP,)
    assert len(positional) == _FLAGS_SLOT + 1, (
        f"位置参数个数与推导出的 creationflags 槽位不符（槽位 {_FLAGS_SLOT}）："
        "CPython 改了 Popen.__init__ 的参数顺序，本测试的构造需要复核"
    )
    captured: dict = {}
    _arm(monkeypatch, captured)
    with pytest.raises(RuntimeError):                     # 老写法在这里会抛 TypeError
        subprocess.Popen(*positional)
    assert "creationflags" not in captured["kwargs"], (
        "位置值还在，又塞了关键字值——真实 Popen 会抛 got multiple values"
    )
    flags = int(captured["args"][_FLAGS_SLOT] or 0)
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP, "调用方的位置 flag 被吃掉了"
    assert flags & subprocess.CREATE_NO_WINDOW


# —— ④ 非 Windows 是 no-op ——

def test_install_is_noop_off_windows(monkeypatch) -> None:
    """非 Windows 连碰都不碰 ``Popen``（打桩唯一平台事实，不动全局 sys.platform）。"""
    before = subprocess.Popen.__init__
    monkeypatch.setattr(platform_facts, "is_windows", lambda: False)
    monkeypatch.setattr(no_console, "_INSTALLED", False)
    assert no_console.install() is False
    assert subprocess.Popen.__init__ is before, "非 Windows 不许动 Popen"
    assert getattr(no_console, "_INSTALLED") is False


# —— ⑤ 系统错误对话框总闸（子进程继承） ——

@WINDOWS_ONLY
def test_error_mode_suppresses_system_dialogs(monkeypatch) -> None:
    """``SetErrorMode`` 真的落到了进程上（读回验证，不是只看调用过）。"""
    kernel32 = _kernel32()
    kernel32.GetErrorMode.restype = ctypes.c_uint
    kernel32.SetErrorMode.argtypes = [ctypes.c_uint]
    saved = int(kernel32.GetErrorMode())
    kernel32.SetErrorMode(0)                              # 清基线，否则断言是白的
    try:
        monkeypatch.setattr(no_console, "_INSTALLED", False)
        assert no_console.install() is True
        mode = int(kernel32.GetErrorMode())
        want = no_console.SEM_FAILCRITICALERRORS | no_console.SEM_NOGPFAULTERRORBOX
        assert mode & want == want, f"进程错误模式没生效（读到 {mode:#x}）"
    finally:
        kernel32.SetErrorMode(saved)


@WINDOWS_ONLY
def test_child_process_inherits_error_mode(monkeypatch) -> None:
    """真子进程读回同一个错误模式：证明护栏罩的是整条子进程链，不是自己一个进程。"""
    kernel32 = _kernel32()
    kernel32.GetErrorMode.restype = ctypes.c_uint
    monkeypatch.setattr(no_console, "_INSTALLED", False)
    assert no_console.install() is True
    proc = subprocess.run(
        [sys.executable, "-c",
         "import ctypes; print(ctypes.WinDLL('kernel32').GetErrorMode())"],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    want = no_console.SEM_FAILCRITICALERRORS | no_console.SEM_NOGPFAULTERRORBOX
    child_mode = int(proc.stdout.strip().splitlines()[-1])
    assert child_mode & want == want, (
        f"子进程没继承错误模式（读到 {child_mode:#x}）：它会弹系统错误对话框"
    )


# —— ⑥ 护栏对真实启动是透明的 ——

@WINDOWS_ONLY
def test_guard_does_not_break_a_real_spawn() -> None:
    """包了一层也必须能真起进程、拿到输出与退出码（护栏不能把 Popen 弄坏）。"""
    proc = subprocess.run(
        [sys.executable, "-c", "print('guard-ok')"],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("guard-ok")


@WINDOWS_ONLY
def test_flag_reaches_the_real_create_process_call() -> None:
    """真起一个进程，读回交给 ``CreateProcessW`` 的那份 ``creationflags``。

    记录器只证明护栏改了**入参**；``_execute_child`` 收到的 flags 才是真正传给建进程
    API 的值（Windows 上它不落在 ``self.creationflags``）——护栏漏在这一步等于没装。
    顺带证明 ``class X(subprocess.Popen)`` 的继承用法没被破坏（``pet/webm_clip.py`` 依赖它）。
    """
    seen: list[int] = []

    class _SpyPopen(subprocess.Popen):
        def _execute_child(self, *args, **kwargs):  # noqa: ANN002
            seen.append(int(args[_EXEC_FLAGS_SLOT] or 0))
            return super()._execute_child(*args, **kwargs)

    proc = _SpyPopen([sys.executable, "-c", "print('spy-ok')"],
                     stdout=subprocess.PIPE, text=True)
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0, out
    assert out.strip().endswith("spy-ok")
    assert seen and seen[0] & subprocess.CREATE_NO_WINDOW, (
        f"护栏没落到真正的建进程入口（creationflags={seen and hex(seen[0])}）"
    )

