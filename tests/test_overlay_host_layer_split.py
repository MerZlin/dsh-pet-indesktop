# -*- coding: utf-8 -*-
"""4.5.0 C 线：宿主层拆分后的**所有权**与**兼容面**守卫。

``pet/overlay_shell.py`` 的宿主管理（宿主表与 ``ScreenHost`` 生命周期、每屏窗口
创建/回收、屏热插拔与拓扑重排、坐标与边界归属）搬进 ``pet/screen_host/``。搬迁
只允许「换家」，不允许换名字、换行为。本文件锁三件事：

1. **公开导入路径不变**：``pet/screen_host.py`` 变成包之后，``ScreenHost`` 等符号
   仍从 ``pet.screen_host`` 取得到（旧 import 一字不改）。
2. **所有权唯一**：宿主管理的每个方法都由宿主层的两个 mixin 定义，``overlay_shell``
   里不存在第二份——同名的另一份实现会让"搬走了"变成谎话，且改一处漏一处。
3. **依赖方向**：宿主层在**模块级**不 import 壳（壳在模块级 import 它）。唯一的
   反向接缝是「建窗时向壳取窗口类」（``hosts.py`` 里的延迟导入）；平台判定不再
   经过壳，改问 ``pet.platform_facts`` —— 壳里那个 ``_IS_MACOS`` 快照已按 F5
   收口删除。这条断言就是那条缝的看门狗。

热插拔的行为等价不在这里重造场景：``tests/test_overlay_hosts_multiscreen.py``
（71 条）、``tests/test_overlay_independent_screens.py``、``test_overlay_screen_
migration.py`` 等既有多屏族现在跑的就是宿主层里的那份实现。本文件只补一条真壳
上的**所有权往返**（补窗 → 移宠到副屏 → 拔屏交回 → 再插回按有意归属回位），
因为它正是"搬完还归谁"的直接证据。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from pet.overlay_shell import OverlayShell
from pet.screen_host import (
    ScreenGeometry,
    ScreenHost,
    ScreenHosts,
    mixed_dpr_notice,
    screen_name,
)
from tests.test_overlay_hosts_multiscreen import (
    FakeScreen,
    _cleanup,
    _install_screens,
    _make_shell,
)

app = QApplication.instance() or QApplication([])

pytestmark = pytest.mark.usefixtures("non_macos_overlay_topology")

PET_DIR = Path(__file__).resolve().parents[1] / "pet"
LAYER_MODULES = {
    "hosts": PET_DIR / "screen_host" / "hosts.py",
    "geometry": PET_DIR / "screen_host" / "geometry.py",
}
#: mixin → 它所在的模块（上面那张表）
LAYER_CLASSES = {ScreenHosts: "hosts", ScreenGeometry: "geometry"}

#: 4.5.0 C 线搬进宿主层的方法（**逐条**，新增宿主管理方法时两边一起加）
HOST_LAYER_METHODS = {
    ScreenHosts: [
        # 宿主表与访问器
        "_main_host", "_screen", "_bounds", "overlay", "behavior", "collision",
        "physics", "_probe", "_throw_egg", "hosts", "host_for_sprite",
        "host_for_screen", "_host_of", "_host_of_screen", "_init_host_state",
        # 创建与回收
        "_create_host", "_host_overlay_window", "_wire_host",
        "_wire_sprite_removed_hooks", "_adopt_new_host", "_discard_partial_host",
        "_dismantle_host",
        # 屏信号与热插拔
        "_wire_screen_signals", "_connect_screen_signal", "_disconnect_screen_signal",
        "_connect_host_screen", "_disconnect_host_screen", "_feed_screen_dpr",
        "_refresh_tick_interval", "handle_geometry_changed", "handle_screen_added",
        "handle_screen_removed", "handle_primary_screen_changed", "_fallback_screen",
        "_migrate_to_screen",
        # 拓扑重排事务
        "_topology_needs_reconcile", "_reconcile_hosts_for_dpi", "_run_topology_pass",
        "_reconcile_hosts_locked", "_flush_deferred_geometry_save",
    ],
    ScreenGeometry: [
        # 屏集合与拓扑判定
        "_seed_screens", "_screens", "_mixed_dpr", "_scaled_multi_screen",
        "_active_multi", "_multi_window",
        # 跨窗坐标换算
        "_window_physical_origin", "_window_scale", "_window_frame", "_sprite_pos_in",
        # 窗口矩形与活动区
        "_host_window_rect", "_probe_bounds", "_host_activity",
        "_desktop_bounds", "_screen_rect", "_activity_rects",
        # 屏归属与 DPR
        "_screen_at_global", "_center_distance", "_screen_of_sprite",
        "_advance_screen_sync", "_sync_sprite_screens",
        # 身体框 ↔ 矩形比例
        "_body_ratio", "_place_body_ratio",
        # 已应用矩形 / 比例快照与回位 / 几何应用
        "_compute_screen_rect_in_host", "_screen_rect_in_host",
        "_remember_applied_screen_rect", "_capture_screen_ratios",
        "_restore_screen_ratios", "_geometry_plan", "_apply_geometry",
        "_sync_host_geometry",
    ],
}


# ---------------------------------------------------------------- 1. 公开面不变
def test_screen_host_package_keeps_legacy_public_symbols():
    """``pet/screen_host`` 从单文件变包：旧导入路径与符号一个都不能少。"""
    import pet.screen_host as package

    assert hasattr(package, "__path__"), "pet.screen_host 必须是包（不再是单文件）"
    # 旧 import 原样可用（AGENTS 与多处注释都指向 pet.screen_host.ScreenHost）
    assert package.ScreenHost is ScreenHost
    assert package.host.ScreenHost is ScreenHost
    assert package.ScreenHosts is ScreenHosts
    assert package.ScreenGeometry is ScreenGeometry
    assert package.screen_name is screen_name
    assert package.mixed_dpr_notice is mixed_dpr_notice
    # ScreenHost 仍是"一张窗 + 一份控制器组"那个类，不能被换成无关替身
    assert {"tick", "set_bounds", "set_activity", "apply_activity"} <= set(
        dir(ScreenHost))


def test_screen_name_is_the_single_naming_implementation():
    """屏名（持久化身份）只有宿主层一份实现；拿不到名字必须是 ``"?"``。"""
    assert screen_name(FakeScreen((0, 0, 10, 10), (0, 0, 10, 10), name="MAIN")) == "MAIN"
    assert screen_name(object()) == "?"
    # 壳侧沿用的私有名就是宿主层这一个函数（不是第二份拷贝）
    import pet.overlay_shell as shell_mod

    assert shell_mod._screen_name is screen_name


# ---------------------------------------------------------------- 2. 所有权唯一
def test_host_management_is_owned_by_the_host_layer():
    """每条宿主管理方法都由宿主层的 mixin 定义，壳里没有第二份。

    断言 ``OverlayShell`` 上取到的**就是**那个函数对象（同一个 ``__qualname__``、
    同一条 ``__code__``），而不是委托壳/拷贝。
    """
    for layer, names in HOST_LAYER_METHODS.items():
        for name in names:
            assert name in layer.__dict__, f"{layer.__name__}.{name} 丢了"
            assert name not in OverlayShell.__dict__, (
                f"{name} 又在 OverlayShell 里被定义了——宿主管理只许有一个家")
            raw = layer.__dict__[name]
            expected = raw.__func__ if isinstance(raw, staticmethod) else raw
            inherited = getattr(OverlayShell, name)
            assert inherited is expected, (
                f"{name} 不是宿主层那一份（有委托/拷贝层）")


def test_overlay_shell_source_has_no_host_management_definitions():
    """源码级同一件事：``overlay_shell.py`` 里不许再长出这些方法。"""
    tree = ast.parse((PET_DIR / "overlay_shell.py").read_text(encoding="utf-8"))
    defined = {node.name for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    moved = {name for names in HOST_LAYER_METHODS.values() for name in names}
    assert moved & defined == set()
    # 反向：宿主层模块里必须**定义**（不是 import）这些名字
    for layer, names in HOST_LAYER_METHODS.items():
        path = LAYER_MODULES[LAYER_CLASSES[layer]]
        module_tree = ast.parse(path.read_text(encoding="utf-8"))
        defined_in_layer = {node.name for node in ast.walk(module_tree)
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        missing = set(names) - defined_in_layer
        assert not missing, f"{path.name} 缺少 {sorted(missing)}"


# ---------------------------------------------------------------- 3. 依赖方向
def test_host_layer_names_do_not_shadow_qt_object_api():
    """mixin 排在 QObject **之前**：宿主层的名字不许与 QObject 的 API 同名。

    同名会让「Qt 侧那一面」在 Python 里静默解析到本层（例如将来 QObject 真加了
    一个同名方法，调用方以为在调 Qt，实际调到宿主层）。本刀搬了 70 个名字，这条
    守住"搬进来的时候没撞"。
    """
    from PySide6.QtCore import QObject

    qt_names = {name for name in dir(QObject) if not name.startswith("__")}
    clash = {name for names in HOST_LAYER_METHODS.values() for name in names} & qt_names
    assert not clash, f"宿主层名字遮蔽了 QObject API：{sorted(clash)}"


def test_host_layer_does_not_import_the_shell_at_module_level(monkeypatch):
    """宿主层模块级不许 import 壳；唯一的反向接缝只能留在函数体里。

    锁的是**当前这套**依赖，不是历史的 import 文本：平台判定已经不走壳（几何层
    现读 ``pet.platform_facts.is_macos()``，壳里的 ``_IS_MACOS`` 快照已删），
    所以反向接缝只剩「建窗取窗口类」一条，且它必须在函数体内。
    """
    module_level = []
    lazy = []
    for path in sorted((PET_DIR / "screen_host").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):       # 函数体内的延迟导入也要看见（好逐条核对）
            if not isinstance(node, ast.ImportFrom):
                continue
            # ``from ..overlay_shell import X`` 的壳名在 module 上，
            # ``from .. import overlay_shell`` 的壳名在 names 上——两种写法都要认，
            # 否则「换个写法就绕过守卫」正是这条断言要防的事。
            target = "." * (node.level or 0) + (node.module or "")
            imported = {alias.name for alias in node.names}
            if "overlay_shell" not in target and "overlay_shell" not in imported:
                continue
            (module_level if node in tree.body else lazy).append(
                (path.name, ast.unparse(node)))
    assert not module_level, f"宿主层模块级 import 了壳（循环依赖）：{module_level}"
    assert lazy == [("hosts.py", "from ..overlay_shell import ShellOverlayWindow")], (
        f"反向接缝与已知的一套不一致（多一条 = 多一处环，少一条 = 静默缺一路）：{lazy}")
    # 平台判定走唯一事实源：几何层的 _is_macos 必须**每次现读** platform_facts，
    # 不能又变成某个模块里的常量快照（那正是 F5 收口要消灭的写法）。
    from pet import platform_facts
    from pet.screen_host import geometry

    monkeypatch.setattr(platform_facts, "is_macos", lambda: True)
    assert geometry._is_macos() is True
    monkeypatch.setattr(platform_facts, "is_macos", lambda: False)
    assert geometry._is_macos() is False


# ---------------------------------------------------------------- 4. 热插拔所有权往返
def test_hotplug_round_trip_keeps_host_ownership_and_members(tmp_path, monkeypatch):
    """补窗 → 移宠到副屏 → 拔屏交回 → 再插回：宿主归属与成员归属都不丢。

    混合 DPR（1.0 / 2.0）逼出每屏一窗形态；全程事件驱动，不靠 sleep。
    """
    main = FakeScreen((0, 0, 1920, 1080), (0, 0, 1920, 1040), dpr=1.0, name="MAIN")
    left = FakeScreen((-1920, 0, 1920, 1080), (-1920, 0, 1920, 1040), dpr=2.0, name="LEFT")
    _install_screens(monkeypatch, main, left)
    shell = _make_shell(tmp_path, main)
    try:
        assert len(shell.hosts()) == 2, "混合缩放必须一屏一窗"
        assert shell._main_host is shell.hosts()[0]
        assert shell._main_host.screen is main
        assert shell.host_for_screen(left).screen is left
        # 起始归属在主屏：有第二张宿主不等于宠会被搬过去
        assert shell._host_of(shell.sprite).screen is main

        # 移宠到副屏：归属与成员都在副屏宿主上
        assert shell.move_sprite_to_screen(shell.sprite, left)
        assert shell._host_of(shell.sprite).screen is left
        assert shell.sprite in shell.host_for_screen(left).overlay.sprites

        # 拔屏：副屏宿主被拆，成员交回存活宿主（不留在已关闭的窗里）
        shell.handle_screen_removed(left)
        assert [host.screen for host in shell.hosts()] == [main]
        assert shell.host_for_screen(left) is None
        assert left not in shell._screens()
        survivor = shell._host_of(shell.sprite)
        assert survivor is shell._main_host
        assert shell.sprite in survivor.overlay.sprites
        assert shell.sprite.home_screen is main
        body = shell.sprite.body_rect().translated(survivor.overlay.geometry().topLeft())
        assert QRect(survivor.screen.availableGeometry()).contains(body), (
            "交回后必须落在存活宿主的屏内")

        # 再插回：宿主补回来，**有意归属**（LEFT）由拓扑事务按它回位——拔屏期间的
        # 临时落点不会被当成新归属，这正是 _capture/_restore_screen_ratios 的口径。
        shell.handle_screen_added(left)
        assert left in shell._screens()
        assert len(shell.hosts()) == 2
        assert shell.host_for_screen(left).screen is left
        assert shell._host_of(shell.sprite).screen is left
        assert shell.sprite.home_screen is left
        assert shell.sprite in shell.host_for_screen(left).overlay.sprites
    finally:
        _cleanup(shell)
