from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QLabel, QLineEdit, QMessageBox, QTextEdit

from petcore.config import Config, ScopedConfig
from petcore.ui.settings.dialog import SettingsDialog
from tests.test_petcore_settings import FakeHost


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8-sig")
    return path


def test_preview_and_import_split_legacy_config(tmp_path: Path) -> None:
    from petcore.settings_import import apply_import, preview_import

    source = _write(tmp_path / "old/config.json", {
        "scale": 0.5, "on_top": False, "ui_font_size": 16, "weather_city": "杭州",
        "ai_memory_inject": 6, "active_pets": [0, 5], "rx": 0.2, "character": "missing",
        "api_key": "secret", "extra": {"deprecated": 1}, "old_option": True,
        "ai_system_prompt": "Bearer abcdefgh12345678", "local_llm_runtime_path": "other.exe",
    })
    profile = _write(source.with_name("config-slot-0.json"), {
        "scale": 1.25, "click_sound_volume": 0.3, "ui_font_size": 17, "obsolete": True,
    })
    before = (source.read_bytes(), profile.read_bytes())
    root = tmp_path / "current"
    main = Config(root, {"scale": 0.9, "ai_memory_enabled": False, "ui_font_size": 14})
    main.save()
    original = main.path.read_bytes()
    scoped = ScopedConfig(main)
    plan = preview_import(scoped, source)
    assert plan.changes == {
        "scale": 1.25, "always_on_top": False, "ui_font_size": 16, "weather_city": "杭州",
        "ai_memory_inject": 6, "volume": 0.3,
    }
    assert plan.skipped and len(plan.sources) == 2
    assert main.path.read_bytes() == original and main.get("scale") == 0.9
    backup = apply_import(scoped, plan)
    assert (backup / "config.json").read_bytes() == original
    saved = json.loads(main.path.read_text(encoding="utf-8"))
    assert all(saved[k] == v for k, v in plan.changes.items())
    assert saved["ai_memory_enabled"] is False
    assert saved["active_pets"] == [0] and saved["character"] != "missing"
    assert "secret" not in str(saved) and "deprecated" not in str(saved)
    assert not preview_import(scoped, source).changes
    assert before == (source.read_bytes(), profile.read_bytes())
    assert not (root / "migration.json").exists()


def test_only_valid_shared_preferences_override_existing_values(tmp_path: Path) -> None:
    from petcore.settings_import import preview_import

    target = Config(tmp_path, {"scale": 1.3, "volume": 0.7, "chat_layout": "phone"})
    path = _write(tmp_path / "old.json", {
        "on_top": True, "always_on_top": False, "scale": 99, "volume": False,
        "self_talk_enabled": "invalid", "chat_layout": "retired", "ui_font_size": None,
        "self_talk_texts": ["保留的句子"], "ai_temperature": float("nan"),
        "old_option": "unknown", "ai_memory_inject": 2.5, "click_sound_pack": [],
        "playback_speed": 10**400, "weather_city": "\ud800",
    })
    assert preview_import(ScopedConfig(target), path).changes == {
        "always_on_top": False, "self_talk_texts": ["保留的句子"],
    }


def test_legacy_chime_percentages_do_not_change_modern_units(tmp_path: Path) -> None:
    from petcore.settings_import import preview_import

    scoped = ScopedConfig(Config(tmp_path, {"voice_chime_rate": 1.5, "voice_chime_volume": 0.4}))
    source = _write(tmp_path / "old.json", {
        "voice_chime_pitch": 0, "voice_chime_rate": 0, "voice_chime_volume": 80,
    })
    assert preview_import(scoped, source).changes == {"voice_chime_rate": 1.0, "voice_chime_volume": 0.8}
    _write(source, {"voice_chime_pitch": 0, "voice_chime_rate": -70, "voice_chime_volume": 120})
    assert not preview_import(scoped, source).changes
    _write(source, {"schema": 1, "voice_chime_rate": 1.1, "voice_chime_volume": 1})
    assert preview_import(scoped, source).changes == {"voice_chime_rate": 1.1, "voice_chime_volume": 1}


def test_update_related_keys_together_and_preserve_current_only_keys(tmp_path: Path) -> None:
    from petcore.settings_import import apply_import, preview_import

    main = Config(tmp_path, {"stream_capture_mode": True, "stream_capture_keycolor": True})
    scoped = ScopedConfig(main)
    source = _write(tmp_path / "old.json", {"stream_capture_mode": False, "stream_capture_keycolor": False})
    apply_import(scoped, preview_import(scoped, source))
    assert not main.get("stream_capture_mode") and not main.get("stream_capture_keycolor")
    source = _write(source, {"stream_capture_keycolor": True})
    assert not preview_import(scoped, source).changes


@pytest.mark.parametrize("content", ["bad", "[]", "null", "{", "1"])
def test_bad_source_cannot_change_current_config(tmp_path: Path, content: str) -> None:
    from petcore.settings_import import preview_import

    source = tmp_path / "legacy.json"
    source.write_text(content, encoding="utf-8")
    current = Config(tmp_path)
    current.save()
    before = current.path.read_bytes()
    with pytest.raises(ValueError):
        preview_import(ScopedConfig(current), source)
    assert current.path.read_bytes() == before


def test_profile_only_import_and_partial_save_rollback(tmp_path: Path) -> None:
    from petcore.settings_import import apply_import, preview_import

    main = Config(tmp_path, {"scale": 0.7, "ui_font_size": 14})
    main.save()
    child = Config(tmp_path, {"scale": 0.6}, filename="config-pet-3.json")
    scoped = ScopedConfig(main, child)
    source = _write(tmp_path / "old/config-pet-1.json", {"scale": 1.5, "ui_font_size": 18})
    plan = preview_import(scoped, source)
    assert plan.changes == {"scale": 1.5}
    backup = apply_import(scoped, plan)
    assert not (backup / main.path.name).exists()
    assert child.get("scale") == 1.5 and main.get("scale") == 0.7
    assert main.get("ui_font_size") == 14
    before = main.path.read_bytes()
    # 让第二个目标路径不可写，验证已写完的第一个文件与两个内存对象一起恢复。
    child.path = tmp_path / "missing" / "child.json"
    source = _write(tmp_path / "both.json", {"scale": 1.2, "ui_font_size": 16})
    with pytest.raises(OSError):
        apply_import(scoped, preview_import(scoped, source))
    assert main.path.read_bytes() == before
    assert main.get("ui_font_size") == 14 and child.get("scale") == 1.5


def test_only_merge_confirmed_changes_and_window_edits_into_latest_file(tmp_path: Path) -> None:
    from petcore.settings_import import apply_import, preview_import

    main = Config(tmp_path, {"scale": 1.3, "ui_font_size": 14})
    main.save()
    scoped = ScopedConfig(main)
    opened = scoped.snapshot()
    main.set("ui_font_size", 15)
    source = _write(tmp_path / "old.json", {"scale": 1.4})
    plan = preview_import(scoped, source)
    external = Config(tmp_path, opened)
    external.set("ai_memory_inject", 7)
    external.set("addon.preference", "keep")
    external.save()
    before = external.path.read_bytes()
    backup = apply_import(scoped, plan, opened=opened)
    assert (backup / "config.json").read_bytes() == before
    assert main.reload()
    assert main.get("scale") == 1.4 and main.get("ui_font_size") == 15
    assert main.get("ai_memory_inject") == 7 and main.get("addon.preference") == "keep"


@pytest.fixture
def file_picker():
    app = QApplication.instance() or QApplication([])
    attr = Qt.ApplicationAttribute.AA_DontUseNativeDialogs
    previous = app.testAttribute(attr)
    app.setAttribute(attr, True)

    def choose(dialog, source):
        app.processEvents()
        picker = dialog.findChild(QFileDialog)
        assert picker is not None and picker.isVisible()
        if source is None:
            picker.reject()
        else:
            picker.setDirectory(str(source.parent))
            picker.findChild(QLineEdit, "fileNameEdit").setText(source.name)
            assert Path(picker.selectedFiles()[0]).resolve() == source.resolve()
            picker.accept()
        app.processEvents()

    try:
        yield choose
    finally:
        app.setAttribute(attr, previous)


@pytest.mark.parametrize("content, expected", [
    (None, None), ("not-json", "不是有效的 JSON"), ('{"obsolete":1}', "没有需要更新的设置"),
])
def test_file_cancel_invalid_and_no_change_leave_settings_open(tmp_path: Path, file_picker, content, expected) -> None:
    host = FakeHost(tmp_path)
    host.config.save()
    before = host.config.path.read_bytes()
    path = tmp_path / "old.json"
    if content:
        path.write_text(content, encoding="utf-8")
    dialog = SettingsDialog(host, initial_page="general")
    dialog.show()
    try:
        dialog.page_for_key("general").import_config_button.click()
        file_picker(dialog, path if content else None)
        box = dialog.findChild(QMessageBox)
        if expected:
            assert expected in box.text()
            box.buttons()[0].click()
        else:
            assert box is None
        assert dialog.isVisible() and host.config.path.read_bytes() == before
        assert not list(tmp_path.glob("config-import-backup-*"))
    finally:
        dialog.reject()
        dialog.deleteLater()


@pytest.mark.parametrize("accept", [False, True])
def test_import_from_settings_search_and_confirmation(tmp_path: Path, file_picker, accept: bool) -> None:
    app = QApplication.instance() or QApplication([])
    host = FakeHost(tmp_path)
    host.config.save()
    old = host.config.path.read_bytes()
    original_palette = app.palette()
    palette = QPalette(original_palette)
    palette.setColor(QPalette.ColorRole.Window, QColor("#fcfcfd"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#ffffff"))
    app.setPalette(palette)
    source = _write(tmp_path / "old.json", {"scale": 1.35, "ui_font_size": 16, "removed": 1})
    dialog = SettingsDialog(host, initial_page="appearance")
    dialog.show()
    try:
        dialog.search.setText("导入旧配置")
        app.processEvents()
        page = dialog.page_for_key("general")
        button = page.import_config_button
        assert dialog.stack.currentWidget() == page
        assert button.isVisible() and button.accessibleName() == "导入旧配置"
        button.setFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)
        file_picker(dialog, source)
        box = dialog.findChild(QMessageBox)
        assert box is not None and box.isVisible()
        assert "全局 1 项" in box.text() and "本宠 1 项" in box.text()
        assert "跳过 1 项" in box.text()
        assert box.defaultButton().text() == "取消"
        label = box.findChild(QLabel, "qt_msgbox_label")
        assert label.palette().windowText().color().lightness() < 128
        detail = next(b for b in box.buttons() if b.text() == "查看项目")
        detail.click()
        assert "桌宠大小" in box.findChild(QTextEdit).toPlainText()
        assert detail.text() == "收起项目"
        detail.click()
        if accept:
            next(b for b in box.buttons() if b.text() == "导入并保存").click()
        else:
            QTest.keyClick(box, Qt.Key.Key_Escape)
        app.processEvents()
        if accept:
            assert not dialog.isVisible() and dialog.result() == QDialog.DialogCode.Accepted
            assert host.window.scale == 1.35
            saved = json.loads(host.config.path.read_text(encoding="utf-8"))
            assert saved["scale"] == 1.35 and saved["ui_font_size"] == 16
        else:
            assert dialog.isVisible() and host.config.path.read_bytes() == old
    finally:
        app.setPalette(original_palette)
        if dialog.isVisible():
            dialog.reject()
        dialog.deleteLater()
