# -*- coding: utf-8 -*-
"""「混合缩放跨屏（试验）」设置行：默认关、重启级、实测提示、自动回退说明。

这一行是混合 DPI 跨屏（issue #360/#361）的**唯一**入口，契约见
``docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md``。本文件只管设置面的行为
契约（几何与回退行为在 ``tests/test_screen_host_mixed_cross_screen.py``）：

1. 默认关：出厂默认 False，行初值跟着配置；
2. 保存 round trip：勾选 → ``_write_config`` 落盘 → 重开对话框读回；
3. 文案必须写明「试验」「默认关闭」「重启后生效」以及"算不准就自动收回"；
4. 作用域是全局键（行内标注走 ``GLOBAL_SCOPE_ROWS`` 同一套）；
5. 非 overlay 拓扑置灰 + 说明（legacy 没有第二个读点）；
6. 默认值标记与单项重置可用（登记在 ``settings_default_marks``）；
7. 归一化：手写字符串 ``"false"`` 不许被当成开。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import pet.modern_settings_dialog as settings_mod  # noqa: E402
import pet.settings_pet_controls as pet_controls  # noqa: E402
from pet import settings_default_marks  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.modern_settings_dialog import SettingRow  # noqa: E402
from pet.settings_pet_controls import GLOBAL_SCOPE_NOTE  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "mixed_cross_screen"
CONFIG_KEY = "allow_cross_screen_mixed_dpr"


def _dialog(tmp_path, monkeypatch, *, overlay=True):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    monkeypatch.setattr(pet_controls, "_is_overlay_topology", lambda: overlay)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def _row(dialog) -> SettingRow:
    row = dialog.findChild(SettingRow, f"settingRow_{ROW_KEY}")
    assert row is not None, "常规域「窗口与系统」必须有这一行"
    return row


def test_row_defaults_to_off_and_saves_round_trip(tmp_path, monkeypatch):
    """默认关是这次交付的安全边界：不可验证的路径不许变成默认。"""
    cfg = Config(base=tmp_path)
    assert cfg.get(CONFIG_KEY) is False, "出厂默认必须是关"
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        row = _row(dialog)
        assert row.control.isChecked() is False, "行初值跟着配置（默认关）"
        row.control.setChecked(True)
        assert dialog._write_config() is True
    finally:
        dialog.close()

    assert Config(base=tmp_path).get(CONFIG_KEY) is True, "勾选必须落盘"
    reopened = _dialog(tmp_path, monkeypatch)
    try:
        assert _row(reopened).control.isChecked() is True
        _row(reopened).control.setChecked(False)
        assert reopened._write_config() is True
    finally:
        reopened.close()
    assert Config(base=tmp_path).get(CONFIG_KEY) is False


def test_row_copy_states_the_experimental_boundary(tmp_path, monkeypatch):
    """文案四件事缺一不可：试验 / 默认关闭 / 重启后生效 / 算不准就自动收回。

    最后一条是诚实边界：本机没有混合缩放的物理双屏，真实可见/可点没验过；用户
    必须能在点之前知道"这台机器可能不生效，而且不生效时会自己收回去"。
    """
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        row = _row(dialog)
        hint = row.label.text() + row.hint_label.text()
        assert "试验" in row.label.text(), "标题里必须标出试验（默认关时更要标）"
        assert "默认关闭" in hint
        assert "重启后生效" in hint
        assert "只留在启动那块屏" in hint, "回退表现要写出来，不能只说“可能不支持”"
        assert "缩放不一致" in hint, "必须写清它只在缩放不一致时有用"
    finally:
        dialog.close()


def test_row_declares_the_global_scope_note(tmp_path, monkeypatch):
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        row = _row(dialog)
        assert row.scope_note.text() == GLOBAL_SCOPE_NOTE
        assert GLOBAL_SCOPE_NOTE not in row.hint_label.text(), "同一句不许出现两遍"
        assert (ROW_KEY, GLOBAL_SCOPE_NOTE) in pet_controls.GLOBAL_SCOPE_ROWS
        assert GLOBAL_SCOPE_NOTE in row.control.accessibleDescription()
        assert pet_controls.MIXED_CROSS_SCREEN_HINT.endswith(GLOBAL_SCOPE_NOTE)
    finally:
        dialog.close()


def test_row_is_greyed_out_in_the_legacy_topology(tmp_path, monkeypatch):
    """legacy 单窗自己就是一个真窗口、本来就能被拖到别的显示器：置灰 + 说明。"""
    dialog = _dialog(tmp_path, monkeypatch, overlay=False)
    try:
        row = _row(dialog)
        assert row.control.isEnabled() is False
        assert row.control.toolTip() == "仅单合成窗（overlay）拓扑生效"
        assert row.hint_label.text(), "置灰不等于隐藏：说明照旧在"
    finally:
        dialog.close()


def test_row_has_a_comparable_default(tmp_path, monkeypatch):
    assert settings_default_marks._ROW_DEFAULT_PATHS[ROW_KEY] == CONFIG_KEY
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        row = _row(dialog)
        assert row.default_reset_button.isHidden(), "默认态不出「已修改」入口"
        row.control.setChecked(True)
        app.processEvents()
        assert not row.default_reset_button.isHidden(), (
            "勾上之后要出「已修改」标记与单项重置入口")
    finally:
        dialog.close()


@pytest.mark.parametrize("raw,expected", [
    ("false", False), ("0", False), ("", False), (None, False),
    (False, False), (True, True),
])
def test_config_normalizes_hand_written_values(tmp_path, raw, expected):
    """手写配置：字符串 "false" 不许被当成开（同其它布尔键的归一化口径）。"""
    cfg = Config(base=tmp_path)
    cfg.data[CONFIG_KEY] = raw
    cfg._normalize_pet_settings()
    assert cfg.data[CONFIG_KEY] is expected
