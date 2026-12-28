"""Tray and settings recover the primary pet, including from a child's settings."""
from __future__ import annotations

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from petcore.config import Config
from petcore.platform import screens
from petcore.ui.app import CoreHost
from petcore.ui.pet_manager import PetManager


@pytest.fixture
def family(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set('edge_probe_enabled', False)
    cfg.set('multi_screen', False)
    cfg.set('collision_enabled', False)
    cfg.save()
    host = CoreHost(app, cfg, tmp_path, ())
    pets = PetManager(host, tmp_path, cfg)
    host.pets = pets
    host.window = main = pets.create_primary(host.character_for('fallback'))
    host.attach_window_shell(main)
    child = pets.spawn()
    assert child is not None
    main.set_visible(False)
    primary = screens.ScreenInfo('main', -1440, 80, 1440, 900, 2.0)
    other = screens.ScreenInfo('old', 0, 0, 1280, 800)
    layout = screens.ScreenLayout((other, primary), primary.name)
    monkeypatch.setattr(screens, 'snapshot_from_qt', lambda: layout)
    main.config.set('screen_name', 'old')
    main.move(450, 220)
    host._active_window = child
    try:
        yield app, host, main, child, primary
    finally:
        host.close_dialogs()
        pets.shutdown()
        host.worker_host.shutdown_all()
        host.market_jobs.shutdown_all(5000)
        app.processEvents()


@pytest.mark.parametrize('source', ['tray', 'primary', 'child'])
def test_recover_primary_at_body_center(family, source):
    app, host, main, child, primary = family
    before = child.body_rect()
    original_size = Config.load(host.root, persist=False).get("ui_font_size")
    if source == 'tray':
        menu = host.build_tray_menu()
        action = next((a for a in menu.actions() if a.text() == '桌宠复位'), None)
        assert action and action.isEnabled()
        action.trigger()
        app.processEvents()
    else:
        target = main if source == 'primary' else child
        host.open_settings(window=target)
        dlg = host.settings_dialog
        dlg.search.setText('桌宠复位')
        app.processEvents()
        button = next((b for b in dlg.findChildren(QPushButton) if b.text() == '桌宠复位'), None)
        assert button and button.isVisible() and button.isEnabled()
        dlg.config.set("ui_font_size", 17)
        button.click()
        assert Config.load(host.root, persist=False).get("ui_font_size") == original_size
        dlg.reject()
    assert main.isVisible()
    x, y, w, h = main.body_rect()
    assert (x + w // 2, y + h // 2) == primary.center
    assert main.config.get('screen_name') == primary.name
    disk = Config.load(host.root, persist=False)
    assert disk.get("screen_name") == primary.name
    assert disk.get("pos_x") == main.x() and disk.get("pos_y") == main.y()
    assert child.body_rect() == before
    assert main.config.get('multi_screen') is False
