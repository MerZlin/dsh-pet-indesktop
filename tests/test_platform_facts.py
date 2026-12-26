# -*- coding: utf-8 -*-
"""F5 平台事实单源守卫（``pet/platform_facts.py``）。

三件事，缺一都不算收口：

1. **事实本体**：三个函数在 Windows / macOS / Linux 上各给什么答案；
2. **seam 联动**：**一处**打桩同时改变「壳/宿主层」与「穿透控制器」的 mac 分支
   —— 这正是审计里"补丁一个不影响另一个"的缺陷判据（P2-16 架构验收）；
3. **常量归零**：``pet/`` 下不许再出现模块级平台常量（AST 扫描，不看 grep 的
   书写形式，``IS_WINDOWS`` / ``_IS_MACOS`` / ``_IS_LINUX`` / ``_IS_WIN`` 全在内）。
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from pet import platform_facts

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"

#: 曾经各自声明过这三件事实的常量名（4 种写法，8 份声明）。归零判据只认名字。
_PLATFORM_CONSTANT_NAMES = frozenset(
    {"IS_WINDOWS", "IS_MAC", "IS_MACOS", "IS_LINUX", "_IS_WIN", "_IS_MAC",
     "_IS_MACOS", "_IS_LINUX", "_IS_WINDOWS"})


# --------------------------------------------------------------- 事实本体：三分支
@pytest.mark.parametrize("platform,expected", [
    ("win32", {"is_windows": True, "is_macos": False, "is_linux": False}),
    ("darwin", {"is_windows": False, "is_macos": True, "is_linux": False}),
    ("linux", {"is_windows": False, "is_macos": False, "is_linux": True}),
    # ``linux2``：旧 CPython 的前缀变体，``startswith("linux")`` 口径不变
    ("linux2", {"is_windows": False, "is_macos": False, "is_linux": True}),
    # 既非三者（如 FreeBSD）时三个都是 False —— 不设"默认平台"
    ("freebsd14", {"is_windows": False, "is_macos": False, "is_linux": False}),
])
def test_the_three_verdicts_on_every_platform(monkeypatch, platform, expected):
    monkeypatch.setattr(sys, "platform", platform)
    assert platform_facts.is_windows() is expected["is_windows"]
    assert platform_facts.is_macos() is expected["is_macos"]
    assert platform_facts.is_linux() is expected["is_linux"]


def test_the_verdicts_are_read_at_call_time_not_at_import(monkeypatch):
    """函数是**调用期**判定：换平台不必重新 import（常量做不到这一点）。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    assert platform_facts.is_macos() is True
    monkeypatch.setattr(sys, "platform", "win32")
    assert platform_facts.is_macos() is False
    assert platform_facts.is_windows() is True


@pytest.mark.parametrize("platform,os_name,expected", [
    # CPython 只在 win32 上给出 ``os.name == "nt"``，macOS / Linux 都是 ``"posix"``。
    ("win32", "nt", True),
    ("darwin", "posix", False),
    ("linux", "posix", False),
])
def test_the_two_former_windows_spellings_agree(monkeypatch, platform, os_name, expected):
    """原先两种 Windows 写法（``sys.platform == "win32"`` 与 ``os.name == "nt"``）
    在受支持平台上同真同假 —— 这是它们能并成 ``is_windows()`` 的依据。

    「同真同假」说的是**真实平台上的配套取值**，所以两种写法必须一起打桩：单独把
    ``sys.platform`` 拧到 win32 再把 ``os.name`` 拧到 posix，构造出的是 CPython
    给不出的组合，此时两者不一致并不构成反例（那只是打桩构造的怪平台）。"""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "name", os_name)
    assert (os.name == "nt") is expected
    assert platform_facts.is_windows() is expected


# ------------------------------------------------------- seam 联动：一处打桩，两个模块
def _shown_widget() -> QWidget:
    widget = QWidget()
    widget.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
    widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    widget.resize(320, 240)
    widget.show()
    app.processEvents()
    return widget


def test_one_patch_flips_the_shell_and_the_passthrough_together(monkeypatch):
    """P2-16 架构验收：``monkeypatch.setattr(platform_facts, "is_macos", ...)``
    之后，壳/宿主层的 mac 判定与穿透控制器的 mac 短路**同时**生效。

    改造前这是两份常量（``overlay_shell._IS_MACOS`` 与
    ``platform_passthrough._IS_MACOS``），补丁一份另一份照旧 —— 于是"mac 分支
    的用例通过"并不代表穿透模块真走了 mac 分支。本用例就是那条缺陷的守卫：
    **只打一处桩**，两个断言一起绿。
    """
    from pet import platform_passthrough as pp
    from pet.screen_host import geometry

    flag = Qt.WindowType.WindowTransparentForInput

    widget = _shown_widget()
    controller = pp.QtPerPixelInputController(widget)
    try:
        # 非 mac：读回收敛 —— 外部把原生标志写走后，下一拍必须纠回来（返回 True）。
        monkeypatch.setattr(platform_facts, "is_macos", lambda: False)
        assert geometry._is_macos() is False
        assert controller._apply_through(True) is True
        widget.windowHandle().setFlag(flag, False)
        assert controller._apply_through(True) is True, "非 mac 必须读回收敛"

        # 同一处桩改成 mac：两个模块同时换分支。
        monkeypatch.setattr(platform_facts, "is_macos", lambda: True)
        assert geometry._is_macos() is True, "壳/宿主层的 mac 分支没跟着联动"
        # 同一个「读回不可信、自记状态仍是目标态」的世界：非 mac 上一拍刚收敛过
        # （返回 True），mac 这一拍必须以自记状态为准（返回 False）。
        widget.windowHandle().setFlag(flag, False)
        assert controller._apply_through(True) is False, (
            "穿透控制器的 mac 短路没跟着联动：读回不可信时应以自记状态为准")
    finally:
        controller.stop()
        widget.close()


def test_one_patch_flips_the_job_layer_and_the_governor_together(monkeypatch):
    """同一条 seam 也覆盖 Windows 侧：``is_windows`` 一处打桩，Job Object 前置
    判定与电源读数同时换分支（原先 ``job.py`` 与 ``tick_governor.py`` 各有一份）。"""
    from pet import tick_governor
    from pet.agent_exec import job

    monkeypatch.setattr(platform_facts, "is_windows", lambda: False)
    assert job.platform_available() is False

    def _boom():
        raise AssertionError("非 Windows 不得触碰 GetSystemPowerStatus")

    monkeypatch.setattr(tick_governor, "_windows_ac_line_status", _boom)
    assert tick_governor._read_system_power_status() is None, "非 Windows 不得查电源"
    assert tick_governor.read_power_status() is True, "非 Windows 恒按 AC"


# ------------------------------------------------------------- 常量归零：AST 扫描
def _platform_constants(path: Path) -> list[str]:
    """文件里所有平台常量的 ``相对路径:行号:名字``。

    判据是「赋值目标是那 9 个名字之一」，与书写形式（``==`` / ``os.name`` /
    引号风格）无关 —— 换一种写法绕不过去。不看层级：模块级与函数内的同名赋值
    都算（函数内重新缓存一份平台快照同样是第二真源）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in _PLATFORM_CONSTANT_NAMES:
                found.append(f"{path.relative_to(ROOT).as_posix()}:{target.lineno}:{target.id}")
    return found


def test_no_platform_constants_survive_under_pet():
    """P2-16 架构验收：``pet/`` 下平台常量声明数 = **0**。

    原先 7 个文件 9 份声明（``agent_exec/job.py`` / ``assistant/artifacts.py`` /
    ``autostart.py`` ×3 / ``overlay_shell.py`` / ``platform_passthrough.py`` /
    ``tick_governor.py`` / ``win_job.py``）。它们现在一律走 ``pet.platform_facts``。
    另外三份名字不同、事实相同、且是 import 期快照的也一并归零：
    ``speech_bubble._MAC``、``overlay_instance_gate.TAKEOVER_OS_GUARDED``。
    """
    offenders: list[str] = []
    for path in sorted(PET.rglob("*.py")):
        offenders.extend(_platform_constants(path))
    assert offenders == [], "平台常量必须归零，改调 pet.platform_facts：" + ", ".join(offenders)


# ------------------------------------------------ 内联判断：白名单（逐条有理由）
#: ``sys.platform`` / ``os.name`` 允许继续出现的地方 —— **只允许适配层自身**。
#: 每一条都写明"为什么这不是平台事实判断"。
_ADAPTER_WHITELIST = {
    "pet/platform_mac.py": (
        "Cocoa 适配层内部：这里问的不是『该走哪条实现』（分派已在调用方/"
        "platform_facts 完成），而是『本平台专属的绑定此刻能不能真落地』。"
        "六个判据都是『拿不到 NSView/CGDisplay 就安全 no-op』的守卫（见各函数 "
        "docstring 的『非 cocoa 平台是安全 no-op』），与平台分派无关。"),
    "pet/platform_linux.py": (
        "X11 适配层内部：『只在 linux 且确有 libxcb 时才走』的守卫，是本层对自己"
        "能否落地的自检（模块 docstring「死代码边界」已写明）。"),
    "pet/platform_x11_input.py": (
        "X11 输入区域适配层内部：同上，非 linux 一律 (False, 'not-linux') 是本层"
        "对调用方的返回值契约。"),
}

#: 判据本身。归属模块 ``pet/platform_facts.py`` 当然要读平台。
_OWNING_MODULE = "pet/platform_facts.py"


def _platform_reads() -> dict[str, list[int]]:
    """``pet/`` 下每个文件里 ``sys.platform`` / ``os.name`` 出现的行号（AST 级）。

    用 AST 而不是 grep：``sys.platform`` 写在字符串/注释里是**解释**，不是判定；
    这里只认 ``ast.Attribute``（``sys.platform`` / ``os.name``）真实取值的位置。
    """
    found: dict[str, list[int]] = {}
    for path in sorted(PET.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and (node.value.id, node.attr) in {("sys", "platform"), ("os", "name")}
        ]
        if hits:
            found[path.relative_to(ROOT).as_posix()] = sorted(hits)
    return found


def test_only_the_owning_module_and_the_adapters_read_the_platform():
    """P2-19 基线锁定：``pet/`` 下读平台的地方 = ``platform_facts`` + 3 个适配层。

    探针模块之外**零**命中 —— 178 处内联判断按四批（P2-16…19）收口，任何新增的
    ``sys.platform`` / ``os.name`` 判定都会让这条红。要加新平台判据，请调
    ``pet.platform_facts``；确实属于某个适配层内部的落地自检，把它加进
    ``_ADAPTER_WHITELIST`` 并写清理由（不许写「未分类 / 待整理」）。

    ``pet/platform_win.py`` 已不在名单里：旧债裁决 #8 把平台探针搬进
    ``pet/desktop_facts.py`` 之后，它只调 ``platform_facts.is_windows()``，
    不再自读 ``sys.platform`` / ``os.name``（过期豁免由下面那条用例咬住）。
    """
    allowed = {_OWNING_MODULE, *_ADAPTER_WHITELIST}
    offenders = sorted(set(_platform_reads()) - allowed)
    assert offenders == [], (
        "平台判定必须走 pet.platform_facts，以下文件仍在自读平台："
        + ", ".join(f"{p}:{_platform_reads()[p]}" for p in offenders))


def test_the_whitelist_entries_are_really_used(tmp_path):
    """白名单不许留空条目：每一条都必须确有命中（否则是过期的豁免）。"""
    reads = _platform_reads()
    stale = [path for path in _ADAPTER_WHITELIST if path not in reads]
    assert stale == [], f"白名单里这些文件已经不再自读平台，请删掉条目：{stale}"
    assert all(reason.strip() for reason in _ADAPTER_WHITELIST.values())


def test_the_fact_functions_carry_no_cache_and_no_import_time_snapshot():
    """拒收条件：给函数套缓存（``functools.lru_cache`` 等）会让打桩在首次调用后
    失效。三个函数不许有装饰器、不许读模块级快照。"""
    tree = ast.parse((PET / "platform_facts.py").read_text(encoding="utf-8"))

    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "functools" not in imported, "平台事实函数不许加缓存层（补丁会失效）"

    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert set(funcs) >= {"is_windows", "is_macos", "is_linux"}
    for name in ("is_windows", "is_macos", "is_linux"):
        assert funcs[name].decorator_list == [], f"{name} 不许加装饰器（会挡住 monkeypatch）"
        body = ast.dump(funcs[name])
        assert "sys" in body and "platform" in body, (
            f"{name} 必须自己读 sys.platform，不许读别人的快照")
