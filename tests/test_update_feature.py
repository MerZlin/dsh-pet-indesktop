# -*- coding: utf-8 -*-
"""自动更新功能的 UI/进程接线回归。"""

from __future__ import annotations

import gc
import logging
import threading
import time
import weakref

import pytest

pytest.importorskip("PySide6")


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _join_worker(name: str, budget: float = 10.0) -> None:
    """等具名 worker 收口（枚举里看不到它 = 收完）；期间推进事件循环。"""
    app = _qapp()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if not any(t.name == name and t.is_alive() for t in threading.enumerate()):
            return
        time.sleep(0.005)
    raise AssertionError(f"worker 线程 {name} 没有收口")


def _pump_until(condition, budget: float = 10.0) -> bool:
    app = _qapp()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(condition())


def _drop(widget) -> None:
    """按产品里的真次序销毁：`deleteLater` 定向派发，再丢掉最后一份 Python 引用。"""
    from PySide6.QtCore import QCoreApplication, QEvent

    widget.deleteLater()
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)


def _capture_uncaught():
    caught: list = []
    previous = threading.excepthook

    def hook(args):
        caught.append((args.exc_type.__name__, str(args.exc_value)))

    threading.excepthook = hook
    return caught, previous



def test_settings_has_version_footer_and_update_page(tmp_path, monkeypatch):
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dialog = settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=False)
    try:
        labels = [dialog.sidebar.item(i).text() for i in range(dialog.sidebar.count())]
        assert labels[-1] == "更新"
        assert dialog.version_footer.objectName() == "settingsVersion"
        assert dialog.version_footer.text().startswith("版本 v")
        assert dialog.update_page.findChild(settings_mod.QPushButton, "checkUpdateButton") is not None
        assert dialog.update_page.findChild(settings_mod.QPushButton, "installUpdateButton") is not None
        assert dialog.select_page("更新") is True
        assert dialog.sidebar.currentItem().text() == "更新"
    finally:
        dialog.close()


def test_settings_update_page_does_not_write_config(tmp_path, monkeypatch):
    from pet import updater
    from pet.config import Config
    from pet.update_settings import UpdatePage

    _qapp()
    config = Config(tmp_path)
    before = config.path.read_bytes() if config.path.exists() else None
    page = UpdatePage(config, include_chat=False)
    # 模拟版本必须比当前 __version__ 新（版本号会随发布上涨，写死必腐坏）
    from pet import __version__ as _cur
    _parts = [int(x) for x in _cur.split(".")]
    _parts[-1] += 1
    newer = ".".join(str(x) for x in _parts)
    release = {
        "version": newer,
        "notes": "notes",
        "assets": {},
        "asset_details": {},
        "html_url": "https://github.com/MerZlin/dsh-pet-indesktop/releases",
    }
    page._on_check_finished(release)
    assert page.status_label.text().startswith(f"发现 v{newer}")
    after = config.path.read_bytes() if config.path.exists() else None
    assert after == before
    page.close()


def test_settings_process_page_deep_link_is_passed(tmp_path, monkeypatch):
    from pet.app import AppShell
    from pet.config import Config

    shell = AppShell.__new__(AppShell)
    shell.config = Config(tmp_path)
    shell._settings_process_running = lambda: False
    shell._settings_launch_pending = lambda: False
    shell._install_config_watcher = lambda: None
    shell._mark_settings_child = lambda active: None
    calls = []
    monkeypatch.setattr(
        shell,
        "_launch_settings_process",
        lambda instance=None, *, page=None: calls.append((instance, page)) or True,
    )
    instance = object()
    assert shell.open_settings_process(instance, page="更新") is True
    assert calls == [(instance, "更新")]


# ---------------------------------------------------------------- worker 存活兜底
# 审计 P2-5：两条 worker 曾经直接 `self.<signal>.emit(...)`。页面在请求途中被销毁
# （关设置窗 / 析构 / 应用退出）时那一下抛 "Signal source has been deleted"，
# `threading.excepthook` 收一条未处理线程异常，界面永远停在「正在检查更新…」。
# 修法：worker 只拿 `qt_delivery.live_signal` 造的 weakref 投递口；结局投不出去就
# 记一句丢弃，宿主 wrapper 也不再被 worker 帧持有（下面 `ref() is None` 那条断言）。


def test_a_check_result_that_lands_after_the_page_is_gone_is_discarded(
        tmp_path, monkeypatch, caplog):
    from pet import updater
    from pet.config import Config
    from pet.update_settings import UpdatePage

    _qapp()
    started, release = threading.Event(), threading.Event()

    def gated():
        started.set()
        assert release.wait(10), "屏障没有被放行"
        return {"version": "999.0.0"}

    monkeypatch.setattr(updater, "latest_release", gated)
    page = UpdatePage(Config(tmp_path), include_chat=False)
    ref = weakref.ref(page)
    caught, previous = _capture_uncaught()
    try:
        page.check_for_updates()
        assert started.wait(10), "检查线程没有起来"
        _drop(page)
        del page
        gc.collect()
        assert ref() is None, (
            "worker 帧里还留着页面：最后一次 Python 释放会落在非 GUI 线程，"
            "C++ 析构随之在那里发生")
        with caplog.at_level(logging.INFO, logger="pet.qt_delivery"):
            release.set()
            _join_worker("pet-settings-update-check")
    finally:
        # 先放行并等 worker 收口，再换回原钩子：收尾那一刻的异常也要落进 `caught`。
        release.set()
        _join_worker("pet-settings-update-check")
        threading.excepthook = previous

    assert caught == [], f"工作线程把异常抛给了 threading.excepthook：{caught}"
    said = [r.getMessage() for r in caplog.records if "设置页更新检查结局" in r.getMessage()]
    assert said and "丢弃" in said[-1], [r.getMessage() for r in caplog.records]


def test_a_download_result_that_lands_after_the_page_is_gone_is_discarded(
        tmp_path, monkeypatch, caplog):
    from pet import updater
    from pet.config import Config
    from pet.update_settings import UpdatePage

    _qapp()
    started, release = threading.Event(), threading.Event()

    def gated_download(asset, cache_dir, progress=None):
        if progress is not None:
            progress(1, 2)
        started.set()
        assert release.wait(10), "屏障没有被放行"
        raise RuntimeError("下载被打断（测试屏障）")

    monkeypatch.setattr(updater, "select_windows_installer",
                        lambda release_dict, **_kw: {"size": 1, "sha256": "x"})
    monkeypatch.setattr(updater, "can_auto_install", lambda: True)
    monkeypatch.setattr(updater, "update_cache_dir", lambda _dir: str(tmp_path))
    monkeypatch.setattr(updater, "download_asset", gated_download)

    page = UpdatePage(Config(tmp_path), include_chat=False)
    page.release = {"version": "999.0.0", "assets": {}, "asset_details": {}}
    ref = weakref.ref(page)
    caught, previous = _capture_uncaught()
    try:
        page.download_and_install()
        assert started.wait(10), "下载线程没有起来"
        _drop(page)
        del page
        gc.collect()
        assert ref() is None, "worker 帧里还留着页面（进度回调把它带进去了）"
        with caplog.at_level(logging.INFO, logger="pet.qt_delivery"):
            release.set()
            _join_worker("pet-settings-update-download")
    finally:
        release.set()
        _join_worker("pet-settings-update-download")
        threading.excepthook = previous

    assert caught == [], f"工作线程把异常抛给了 threading.excepthook：{caught}"
    said = [r.getMessage() for r in caplog.records if "设置页更新下载结局" in r.getMessage()]
    assert said and "丢弃" in said[-1], [r.getMessage() for r in caplog.records]


def test_a_live_page_still_gets_the_check_result(tmp_path, monkeypatch):
    """存活宿主的正常信号不许被兜底改掉：结局照常落到页面上，按钮恢复可点。"""
    from pet import updater
    from pet.config import Config
    from pet.update_settings import UpdatePage

    _qapp()
    started, release = threading.Event(), threading.Event()

    def gated():
        started.set()
        assert release.wait(10)
        return {"version": "999.0.0", "html_url": "https://example.invalid"}

    monkeypatch.setattr(updater, "latest_release", gated)
    page = UpdatePage(Config(tmp_path), include_chat=False)
    try:
        page.check_for_updates()
        assert started.wait(10)
        release.set()
        _join_worker("pet-settings-update-check")
        assert _pump_until(lambda: "999.0.0" in page.status_label.text()), \
            page.status_label.text()
        assert page.check_button.isEnabled(), "结局落地后「检查更新」必须恢复可点"
    finally:
        page.deleteLater()
        _qapp().processEvents()


def test_a_live_page_still_shows_download_progress_then_the_failure(tmp_path, monkeypatch):
    from pet import updater
    from pet.config import Config
    from pet.update_settings import UpdatePage

    _qapp()
    started, release = threading.Event(), threading.Event()

    def gated_download(asset, cache_dir, progress=None):
        if progress is not None:
            progress(1, 2)
        started.set()
        assert release.wait(10)
        raise RuntimeError("下载被打断（测试屏障）")

    monkeypatch.setattr(updater, "select_windows_installer",
                        lambda release_dict, **_kw: {"size": 1, "sha256": "x"})
    monkeypatch.setattr(updater, "can_auto_install", lambda: True)
    monkeypatch.setattr(updater, "update_cache_dir", lambda _dir: str(tmp_path))
    monkeypatch.setattr(updater, "download_asset", gated_download)

    page = UpdatePage(Config(tmp_path), include_chat=False)
    page.release = {"version": "999.0.0", "assets": {}, "asset_details": {}}
    try:
        page.download_and_install()
        assert started.wait(10)
        release.set()
        _join_worker("pet-settings-update-download")
        assert _pump_until(lambda: "下载或校验失败" in page.status_label.text()), \
            page.status_label.text()
        assert page.progress.value() == 50, "进度两条信号（数值/文字）都要照常落地"
        assert page.check_button.isEnabled()
    finally:
        page.deleteLater()
        _qapp().processEvents()
