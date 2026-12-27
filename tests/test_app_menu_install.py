"""主进程启动链必须装上进程级菜单样式代理（PR #346 收口的最后一段）。

``QMenu`` 在**构造时**就把六个子菜单交互参数（sloppy close / 展开等待 / 滚动）读进
自己的缓存，构造之后再 ``setStyle`` 一律不刷新——所以装配点只能在
``QApplication`` 建好之后、任何菜单创建之前，见
``pet/context_menus/menu_styles/common.py`` 的类 docstring 与本机实测。
设置独立进程入口（``pet/__main__.py::_run_settings``）已接上并有
``tests/test_menu_response.py`` 的同名用例；**主进程**（``pet/app.py::main()``）这条
路在那个分片里没有落地，本文件就是它的回归。

验证方式：真 ``QApplication``（offscreen）+ 真 ``main()`` 启动链。用单实例门在
``AppShell`` 之前把启动链截停（"已有实例在运行"的正常退场路径），所以不建主窗、
不进事件循环，但 ``QApplication`` 创建与样式安装这一段是**产品代码原样执行**的。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

_MENU_HINTS = (
    "SH_Menu_Scrollable",
    "SH_Menu_SubMenuPopupDelay",
    "SH_Menu_SubMenuSloppyCloseTimeout",
    "SH_Menu_SubMenuSloppySelectOtherActions",
    "SH_Menu_SubMenuUniDirection",
    "SH_Menu_SubMenuUniDirectionFailCount",
)


def _arm_main() -> dict:
    from PySide6.QtWidgets import QApplication

    from pet import app as app_mod
    from pet import overlay_instance_gate as gate_mod
    from pet.context_menus.menu_styles.common import ResponsiveMenuStyle

    created = []
    RealQApplication = QApplication

    def _factory(argv):
        # 留住 Python 引用：main() 里的 app 是局部变量，返回后没人持有，
        # PySide 会连 C++ 单例一起回收，之后就查不到 style 了。
        app = RealQApplication(argv)
        created.append(app)
        return app

    app_mod.QApplication = _factory
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        app_mod._default_base = lambda: tmp
        config_dir = tmp / app_mod.APP_DIR_NAME
        holder = gate_mod.OverlayInstanceGate(config_dir)
        assert holder.acquire() is True, "探针进程应能抢到单实例门"
        try:
            code = app_mod.main(["dsh-pet"])
        finally:
            holder.release()

    app = created[0] if created else None
    style = app.style() if app is not None else None
    # 装完代理后**新建**一个菜单：它构造时缓存的就是实际生效的 hint（这才叫活着）
    hints = {}
    if app is not None:
        from PySide6.QtWidgets import QMenu, QStyle

        menu = QMenu()
        try:
            for name in _MENU_HINTS:
                hints[name] = app.style().styleHint(getattr(QStyle.StyleHint, name), None, menu)
        finally:
            menu.deleteLater()
            app.processEvents()
    return {
        "exit_code": code,
        "app_created": app is not None,
        "style_type": type(style).__name__ if style is not None else None,
        "is_responsive": isinstance(style, ResponsiveMenuStyle),
        "base_style_type": (
            type(style.baseStyle()).__name__
            if isinstance(style, ResponsiveMenuStyle) and style.baseStyle() is not None
            else None
        ),
        "base_style_name": (
            style.baseStyle().objectName()
            if isinstance(style, ResponsiveMenuStyle) and style.baseStyle() is not None
            else None
        ),
        "menu_hints": hints,
    }


def _run_probe() -> dict:
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "main"],
        cwd=ROOT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_main_installs_responsive_menu_style_before_any_menu():
    """主进程启动链把应用级菜单代理装上了（否则六个 hint 在主进程里是死的）。"""
    measured = _run_probe()
    assert measured["app_created"] is True, measured
    assert measured["exit_code"] == 0, measured
    assert measured["is_responsive"] is True, (
        "pet.app.main() 没有装进程级菜单样式代理："
        f"app.style() = {measured['style_type']}（菜单子菜单交互参数对主进程仍是死开关）"
    )
    # 代理必须是"套在原有平台样式上"，不能把平台观感换掉
    assert measured["base_style_type"], measured
    # 装完后新建的菜单读到的是代理值 —— 六个 hint 在主进程里真的活了。
    # 期望值取自代理自己的常量（而不是复制一份字面量），这样"调参"不会把它弄红，
    # 只有"主进程没装上代理"才会（那时读到的是平台默认值）。
    from PySide6.QtWidgets import QStyle

    from pet.context_menus.menu_styles.common import ResponsiveMenuStyle

    expected = {
        name: ResponsiveMenuStyle._MENU_HINTS[getattr(QStyle.StyleHint, name)]
        for name in _MENU_HINTS
    }
    assert measured["menu_hints"] == expected, measured["menu_hints"]


if __name__ == "__main__":
    print(json.dumps(_arm_main(), ensure_ascii=False))
