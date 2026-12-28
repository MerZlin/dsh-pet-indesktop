from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, QPoint, QTimer
from PySide6.QtWidgets import QApplication, QMenu


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_visible_menu_action_waits_until_menu_closes(app):
    from petcore.ui.menu_dispatch import connect_action
    menu = QMenu()
    action = menu.addAction("打开设置")
    calls = []
    loop = QEventLoop()
    connect_action(action, lambda: (calls.append(menu.isVisible()), loop.quit()))
    menu.popup(QPoint(50, 50))
    action.trigger()
    assert not calls
    menu.hide()
    budget = QTimer(loop)
    budget.setSingleShot(True)
    budget.timeout.connect(loop.quit)
    budget.start(5000)
    try:
        loop.exec()
    finally:
        budget.stop()
    assert calls == [False]
    menu.close()


def test_native_menu_tracking_waits_for_close_even_when_qwidget_is_not_visible(app, monkeypatch):
    from petcore.ui.menu_dispatch import connect_action
    from PySide6.QtGui import QGuiApplication
    monkeypatch.setattr(QGuiApplication, "platformName", lambda: "cocoa")
    menu = QMenu()
    action = menu.addAction("设置")
    calls = []
    loop = QEventLoop()
    connect_action(action, lambda: (calls.append("opened"), loop.quit()))
    # Cocoa's NSMenu drives these signals without showing a QWidget popup.
    menu.aboutToShow.emit()
    assert not menu.isVisible()
    action.trigger()
    app.processEvents()
    assert not calls
    menu.aboutToHide.emit()
    budget = QTimer(loop)
    budget.setSingleShot(True)
    budget.timeout.connect(loop.quit)
    budget.start(5000)
    try:
        loop.exec()
    finally:
        budget.stop()
    assert calls == ["opened"]
    menu.close()


def test_trayless_recovery_restores_input_and_visibility(app):
    from petcore.ui.recovery import RecoveryWindow
    calls = []
    host = SimpleNamespace(
        set_all_visible=lambda value: calls.append(("visible", value)),
        set_all_click_through=lambda value: calls.append(("through", value)),
        open_settings=lambda: calls.append("settings"),
        quit_app=lambda: calls.append("quit"),
    )
    window = RecoveryWindow(host)
    window.show()
    window.restore_button.click()
    assert calls == [("through", False), ("visible", True)]
    window.close()
    assert window.isMinimized()
    window.hide()
    window.deleteLater()


def test_trayless_recovery_does_not_veto_explicit_application_exit():
    """QApplication.quit sends Close before aboutToQuit; recovery must allow it."""
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    code = textwrap.dedent("""
        from types import SimpleNamespace
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QPushButton
        from petcore.ui.recovery import RecoveryWindow
        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        host = SimpleNamespace(_closing=False, open_settings=lambda: None)
        def quit_app():
            host._closing = True
            app.quit()
        host.quit_app = quit_app
        window = RecoveryWindow(host)
        window.show()
        # Ordinary title-bar close still minimizes, preserving the recovery path.
        assert not window.close()
        assert window.isMinimized()
        window.showNormal()
        button = next(b for b in window.findChildren(QPushButton) if b.text() == "退出应用")
        QTimer.singleShot(0, button.click)
        watchdog = QTimer()
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(lambda: app.exit(73))
        watchdog.start(5000)
        code = app.exec()
        app.shutdown()
        raise SystemExit(code)
    """)
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr or f"quit was vetoed: {result.returncode}"


def test_long_platform_diagnostics_are_not_clipped_in_narrow_settings(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from petcore.config import Config
    from petcore.platform import desktop
    from petcore.ui.settings.page_about import AboutPage
    capabilities = desktop.capabilities
    monkeypatch.setattr(desktop, "capabilities", lambda **_: capabilities(platform="linux", qpa="xcb", environ={"DISPLAY": ":0"}))
    host = SimpleNamespace(root=tmp_path, config=Config(tmp_path), characters=lambda: [], diagnostics=[])
    # Exercise the owning page directly. A full SettingsDialog also constructs
    # audio-device and unrelated extension pages; its native teardown belongs
    # to those lifecycle suites, not to this label-height regression.
    page = AboutPage(host)
    page.resize(480, 680)
    page.show()
    try:
        app.processEvents()
        label = next(label for label in page.findChildren(QLabel) if "全局快捷键：" in label.text())
        assert label.height() >= label.heightForWidth(label.width())
        for width in (720, 450):
            page.resize(width, 680)
            app.processEvents()
            assert label.minimumHeight() >= label.heightForWidth(label.width())
            assert label.height() >= label.heightForWidth(label.width())
    finally:
        page.close()


def test_windows_prepare_environment_sanitizes_qt_vars(tmp_path):
    from petcore.platform import desktop

    bundled = tmp_path / "PySide6" / "plugins"
    (bundled / "platforms").mkdir(parents=True)

    # 1. 清除外部冲突的 QT_QPA_PLATFORM_PLUGIN_PATH 与非 Windows QPA
    env = {
        "QT_PLUGIN_PATH": r"C:\Anaconda3\Library\plugins",
        "QT_QPA_PLATFORM_PLUGIN_PATH": r"C:\Anaconda3\Library\plugins\platforms",
        "QT_QPA_PLATFORM": "xcb",
    }
    desktop.prepare_environment(env, platform="win32", plugin_dir=bundled)
    assert env["QT_PLUGIN_PATH"] == str(bundled)
    assert "QT_QPA_PLATFORM_PLUGIN_PATH" not in env
    assert "QT_QPA_PLATFORM" not in env

    # 2. 保留合法的 Windows QPA（含参数后缀）及匹配的平台插件目录
    env2 = {
        "QT_QPA_PLATFORM": "windows:darkmode=2",
        "QT_QPA_PLATFORM_PLUGIN_PATH": str(bundled / "platforms"),
    }
    desktop.prepare_environment(env2, platform="win32", plugin_dir=bundled)
    assert env2["QT_QPA_PLATFORM"] == "windows:darkmode=2"
    assert env2["QT_QPA_PLATFORM_PLUGIN_PATH"] == str(bundled / "platforms")

    env3 = {"QT_QPA_PLATFORM": "offscreen"}
    desktop.prepare_environment(env3, platform="win32", plugin_dir=bundled)
    assert env3["QT_QPA_PLATFORM"] == "offscreen"


def test_windows_startup_problem_probes_qwindows_plugin(tmp_path, monkeypatch):
    from petcore.platform import desktop

    # 缺失 qwindows.dll 时给出中文诊断与精确路径
    missing_dir = tmp_path / "missing_plugins"
    msg = desktop.startup_problem(platform="win32", qpa="windows", plugins_dir=missing_dir)
    assert "qwindows.dll" in msg
    assert "_internal" in msg

    # offscreen / minimal 跳过 qwindows 预检
    assert desktop.startup_problem(platform="win32", qpa="offscreen", plugins_dir=missing_dir) == ""

    # QPluginLoader.load() 失败时返回中文排查清单 + 原始错误详情
    plugins = tmp_path / "plugins"
    (plugins / "platforms").mkdir(parents=True)
    (plugins / "platforms" / "qwindows.dll").write_bytes(b"MZ")

    class _FailLoader:
        def __init__(self, path: str) -> None:
            self.path = path

        def load(self) -> bool:
            return False

        def errorString(self) -> str:
            return "Cannot load library qwindows.dll: WinError 4551"

    fail_msg = desktop.startup_problem(
        platform="win32",
        qpa="windows",
        plugins_dir=plugins,
        plugin_loader=_FailLoader,
    )
    assert "WinError 4551" in fail_msg
    assert "智能应用控制" in fail_msg

    # load() 成功时调用 unload() 并返回空串
    events: list[str] = []

    class _OkLoader:
        def __init__(self, path: str) -> None:
            events.append(f"init:{path}")

        def load(self) -> bool:
            events.append("load")
            return True

        def unload(self) -> bool:
            events.append("unload")
            return True

    assert (
        desktop.startup_problem(
            platform="win32",
            qpa="windows",
            plugins_dir=plugins,
            plugin_loader=_OkLoader,
        )
        == ""
    )
    assert events[-2:] == ["load", "unload"]

    # cli.main() 遇到 startup_problem 时调用 show_startup_error 并退出码 2
    from petcore import cli

    shown: list[str] = []
    monkeypatch.setattr(desktop, "prepare_environment", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop, "startup_problem", lambda *_a, **_k: "模拟启动失败")
    monkeypatch.setattr(desktop, "show_startup_error", lambda text, **_k: shown.append(text) or True)
    code = cli.main(["--root", str(tmp_path / "data")])
    assert code == 2
    assert shown == ["模拟启动失败"]
