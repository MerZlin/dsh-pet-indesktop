"""菜单子菜单交互参数的安装时机回归（PR #346）。

根因：``QMenu`` 在**构造时**缓存六个子菜单交互参数（sloppy close / sloppy select /
popup delay / 滚动…）。构造之后再 ``setStyle`` 一律无效——旧形态「建完树再逐菜单
递归 setStyle」因此在 offscreen/Windows 上查得到 60/120，行为却一点没变
（2026-10-31 本机实测：每菜单装代理 998.6 ms，完全不装 1004.1 ms，两者等价；
装在 ``QApplication`` 上且早于菜单创建是 0.005 ms）。装配点因此只能是
``QApplication``，而且必须早于第一个 ``QMenu``。

应用级样式是本进程的全局状态，所以凡是会安装它的用例都跑在独立子进程里；同进程
只做"代理本身"的断言（不安装到 QApplication）。
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]

MENU_HINTS = (
    "SH_Menu_Scrollable",
    "SH_Menu_SubMenuPopupDelay",
    "SH_Menu_SubMenuSloppyCloseTimeout",
    "SH_Menu_SubMenuSloppySelectOtherActions",
    "SH_Menu_SubMenuUniDirection",
    "SH_Menu_SubMenuUniDirectionFailCount",
)


# --------------------------------------------------------------------------- 同进程

def test_menu_hints_answer_only_for_qmenu_widgets():
    """应用级代理会经手全进程每一次样式查询：必须只对 QMenu 答覆写值。

    不收窄时非菜单控件会被菜单参数污染（本机实测按钮的 SloppyCloseTimeout 从
    1000 变成 120）。这是应用级安装的前置条件，不是修饰。
    """
    from PySide6.QtWidgets import QApplication, QMenu, QProxyStyle, QPushButton, QStyle

    from pet.context_menus.menu_styles.common import ResponsiveMenuStyle

    class SlowBase(QProxyStyle):
        def styleHint(self, hint, option=None, widget=None, return_data=None):  # noqa: N802
            overrides = {
                QStyle.StyleHint.SH_Menu_Scrollable: 0,
                QStyle.StyleHint.SH_Menu_SubMenuPopupDelay: 100,
                QStyle.StyleHint.SH_Menu_SubMenuSloppyCloseTimeout: 1000,
                QStyle.StyleHint.SH_Menu_SubMenuSloppySelectOtherActions: 0,
                QStyle.StyleHint.SH_Menu_SubMenuUniDirection: 1,
                QStyle.StyleHint.SH_Menu_SubMenuUniDirectionFailCount: 7,
            }
            return overrides.get(hint, super().styleHint(hint, option, widget, return_data))

    app = QApplication.instance() or QApplication([])
    base = SlowBase()
    proxy = ResponsiveMenuStyle(base)
    menu = QMenu()
    button = QPushButton()
    try:
        for name in MENU_HINTS:
            hint = getattr(QStyle.StyleHint, name)
            assert proxy.styleHint(hint, None, menu) == ResponsiveMenuStyle._MENU_HINTS[hint], name
            assert proxy.styleHint(hint, None, button) == base.styleHint(hint, None, button), (
                f"{name}: 非菜单控件必须沿用当前平台样式，不能被菜单参数污染"
            )
            assert proxy.styleHint(hint, None, None) == base.styleHint(hint, None, None), name
    finally:
        menu.deleteLater()
        button.deleteLater()
        app.processEvents()


# ------------------------------------------------------------------ 子进程探针实现

def _slow_base_class():
    from PySide6.QtWidgets import QProxyStyle, QStyle

    class SlowBase(QProxyStyle):
        """模拟一个"慢"的平台样式：sloppy 关闭 1 s，且不帮用户移到同级项。"""

        def styleHint(self, hint, option=None, widget=None, return_data=None):  # noqa: N802
            overrides = {
                QStyle.StyleHint.SH_Menu_Scrollable: 0,
                QStyle.StyleHint.SH_Menu_SubMenuPopupDelay: 100,
                QStyle.StyleHint.SH_Menu_SubMenuSloppyCloseTimeout: 1000,
                QStyle.StyleHint.SH_Menu_SubMenuSloppySelectOtherActions: 0,
                QStyle.StyleHint.SH_Menu_SubMenuUniDirection: 0,
            }
            return overrides.get(hint, super().styleHint(hint, option, widget, return_data))

    return SlowBase


def _legacy_per_menu_class():
    """旧形态：装在菜单上、不做 widget 收窄。留一份副本只为证明它无效。"""
    from PySide6.QtWidgets import QProxyStyle

    from pet.context_menus.menu_styles.common import ResponsiveMenuStyle

    class LegacyPerMenuStyle(QProxyStyle):
        def styleHint(self, hint, option=None, widget=None, return_data=None):  # noqa: N802
            return ResponsiveMenuStyle._MENU_HINTS.get(
                hint, super().styleHint(hint, option, widget, return_data))

    return LegacyPerMenuStyle


def _scroller_tracer_class():
    from PySide6.QtWidgets import QProxyStyle, QStyle

    class ScrollerTracer(QProxyStyle):
        def __init__(self, base=None):
            super().__init__(base)
            self.scroller_paints = 0

        def drawControl(self, element, option, painter, widget=None):  # noqa: N802
            if element == QStyle.ControlElement.CE_MenuScroller:
                self.scroller_paints += 1
            super().drawControl(element, option, painter, widget)

    return ScrollerTracer


def _pump_until(app, predicate, budget=5.0):
    start = time.perf_counter()
    while not predicate() and time.perf_counter() - start < budget:
        app.processEvents()
    elapsed = (time.perf_counter() - start) * 1000
    assert predicate(), "Qt 菜单未在预算内展开"
    return round(elapsed, 3)


def _move(app, menu, action):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    pos = menu.actionGeometry(action).center()
    for _ in range(3):
        QApplication.sendEvent(menu, QMouseEvent(
            QEvent.Type.MouseMove, pos, menu.mapToGlobal(pos),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        ))


def _arm_response(install: str) -> dict:
    """install ∈ {"per_menu", "late_app", "early_app"}；量"同级高亮是否立即跟随"。"""
    from PySide6.QtCore import QEvent, QObject, QPoint, QPointF
    from PySide6.QtGui import QEnterEvent
    from PySide6.QtWidgets import QApplication, QMenu

    from pet.context_menus.menu_styles.common import install_responsive_menu_style
    from pet.context_menus.menu_styles.modern import apply_modern_menu_style

    class HoldPointer(QObject):
        def eventFilter(self, watched, event):  # noqa: N802
            # offscreen 没有真实指针：窗口创建产生的 Enter/Leave 会改写合成出来的
            # 悬停状态，这里固定住它。
            return event.type() in (QEvent.Type.Enter, QEvent.Type.Leave)

    SlowBase = _slow_base_class()
    app = QApplication.instance() or QApplication([])
    app.setStyle(SlowBase())
    if install == "early_app":
        install_responsive_menu_style(app)

    root = QMenu()
    tools = root.addMenu("工具与帮助")
    tools.addAction("检查更新")
    agents = root.addMenu("Agent 联动")
    agents.addAction("Claude Code")
    agents.addAction("Cursor")
    for menu in (root, tools, agents):
        apply_modern_menu_style(menu)
    if install == "per_menu":
        LegacyPerMenuStyle = _legacy_per_menu_class()
        for menu in (root, tools, agents):
            proxy = LegacyPerMenuStyle()
            proxy.setParent(menu)
            menu.setStyle(proxy)
    if install == "late_app":
        install_responsive_menu_style(app)

    root.popup(QPoint(20, 20))
    app.processEvents()
    center = root.rect().center()
    QApplication.sendEvent(
        root, QEnterEvent(QPointF(center), QPointF(center), QPointF(root.mapToGlobal(center))))
    root.installEventFilter(HoldPointer(root))
    _move(app, root, tools.menuAction())
    _pump_until(app, tools.isVisible)
    _move(app, root, tools.menuAction())
    start = time.perf_counter()
    _move(app, root, agents.menuAction())
    immediate = root.activeAction() is agents.menuAction()
    wait_ms = _pump_until(app, lambda: root.activeAction() is agents.menuAction())
    switch_ms = round((time.perf_counter() - start) * 1000, 3)
    submenu_ms = _pump_until(app, agents.isVisible)
    root.close()
    root.deleteLater()
    app.processEvents()
    return {
        "install": install,
        "highlight_immediate": immediate,
        "highlight_wait_ms": wait_ms,
        "switch_total_ms": switch_ms,
        "submenu_open_ms": submenu_ms,
    }


def _arm_scroll() -> dict:
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication, QMenu

    from pet.context_menus.menu_styles.common import install_responsive_menu_style

    SlowBase = _slow_base_class()
    LegacyPerMenuStyle = _legacy_per_menu_class()
    ScrollerTracer = _scroller_tracer_class()
    app = QApplication.instance() or QApplication([])
    tracer = ScrollerTracer(app.style())
    app.setStyle(SlowBase(tracer))

    def long_menu_paints() -> int:
        before = tracer.scroller_paints
        menu = QMenu()
        for index in range(60):
            menu.addAction(f"动作 {index}")
        menu.popup(QPoint(10, 10))
        app.processEvents()
        menu.grab()
        app.processEvents()
        painted = tracer.scroller_paints - before
        menu.close()
        menu.deleteLater()
        app.processEvents()
        return painted

    menu = QMenu()
    for index in range(60):
        menu.addAction(f"动作 {index}")
    proxy = LegacyPerMenuStyle()
    proxy.setParent(menu)
    menu.setStyle(proxy)
    menu.popup(QPoint(10, 10))
    app.processEvents()
    menu.grab()
    app.processEvents()
    per_menu_paints = tracer.scroller_paints
    menu.close()
    menu.deleteLater()
    app.processEvents()

    install_responsive_menu_style(app)
    return {"per_menu_scroller_paints": per_menu_paints,
            "app_level_scroller_paints": long_menu_paints()}


def _arm_settings() -> dict:
    from PySide6.QtWidgets import QApplication

    from pet import __main__ as settings_entry
    from pet.config import Config
    from pet.context_menus.menu_styles.common import (
        ResponsiveMenuStyle,
        install_responsive_menu_style,
    )

    calls = []

    def fake_exec_settings(*args, **kwargs):
        calls.append(1)
        return 0

    settings_entry._exec_settings = fake_exec_settings
    settings_entry._chat_available = lambda: False
    with contextlib.suppress(Exception):
        settings_entry._mac_set_dock_icon_visible = lambda _visible: None
    with tempfile.TemporaryDirectory() as directory:
        code = settings_entry._run_settings(Config(base=Path(directory)))
    app = QApplication.instance()
    first = app.style()
    install_responsive_menu_style(app)
    return {
        "exit_code": code,
        "captured": len(calls),
        "app_style": type(first).__name__,
        "is_responsive": isinstance(first, ResponsiveMenuStyle),
        "idempotent": app.style() is first,
        "pet_app_imported": "pet.app" in sys.modules,
    }


ARMS = {
    "per_menu": lambda: _arm_response("per_menu"),
    "late_app": lambda: _arm_response("late_app"),
    "early_app": lambda: _arm_response("early_app"),
    "scroll": _arm_scroll,
    "settings": _arm_settings,
}


def _run_probe(arm: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), arm], cwd=ROOT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


# -------------------------------------------------------------------- 子进程用例门

def test_legacy_per_menu_style_is_inert_for_sibling_highlight():
    """旧形态（建完树再逐菜单 setStyle）对同级高亮毫无作用——这是 PR #346 的病灶。"""
    measured = _run_probe("per_menu")
    assert measured["highlight_immediate"] is False, measured
    assert measured["highlight_wait_ms"] > 500, measured


def test_late_app_level_install_is_still_inert():
    """菜单构造完才装到 QApplication 上同样无效；装配点不能挪进建树函数。"""
    measured = _run_probe("late_app")
    assert measured["highlight_immediate"] is False, measured
    assert measured["highlight_wait_ms"] > 500, measured


def test_startup_install_makes_sibling_highlight_follow_the_pointer():
    """建菜单之前装到 QApplication 上：同级高亮在鼠标事件内就跟随。"""
    measured = _run_probe("early_app")
    assert measured["highlight_immediate"] is True, measured
    assert measured["highlight_wait_ms"] < 100, measured


def test_long_menu_scroll_arrows_need_the_app_level_proxy():
    """滚动箭头（SH_Menu_Scrollable）同样只认应用级代理。"""
    measured = _run_probe("scroll")
    assert measured["per_menu_scroller_paints"] == 0, (
        "每菜单代理连滚动箭头都拿不到，与完全不装等价"
    )
    assert measured["app_level_scroller_paints"] >= 1, measured


def test_settings_process_installs_the_menu_style_before_any_menu():
    """设置独立进程入口必须装上应用级代理，且不能因此导入 pet.app。"""
    measured = _run_probe("settings")
    assert measured["exit_code"] == 0, measured
    assert measured["captured"] == 1, measured
    assert measured["is_responsive"] is True, (
        f"设置进程入口没装应用级菜单代理（app style = {measured['app_style']}）"
    )
    assert measured["idempotent"] is True, "重复安装不能叠加代理"
    assert measured["pet_app_imported"] is False, "设置进程不得因菜单样式导入 pet.app"


if __name__ == "__main__":
    print(json.dumps(ARMS[sys.argv[1]](), ensure_ascii=False))
