# -*- coding: utf-8 -*-
"""「混合缩放跨屏」这一项已从设置页撤除（4.5 收口，2026-11-30）：能力恒开。

它在 4.5 前半程是一个**试验**开关（``allow_cross_screen_mixed_dpr``，默认关）；
用户在自己的双屏 + 混合 DPI 上实测通过后裁定「这个设置没必要留了」，于是设置行
连同它的复位标记、作用域标注、分组归属、写盘分支一起删掉，能力改为常开。几何与
回退行为（拿不到可信坐标就收回启动屏）在
``tests/test_screen_host_mixed_cross_screen.py``；本文件只管设置面与配置面：

1. 设置页不再有这一行（控件也不构造，不留"隐藏的活开关"）；
2. 复位标记表 / 作用域标注表 / 分组建言里都没有它；
3. 配置键仍在 schema 里（旧用户的值不丢），但它是**兼容键**：没有任何读点，
   不再冒充模块的配置面；
4. 说明文案 ``MIXED_CROSS_SCREEN_HINT`` 随行一起删除（不再有第二个消费者）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

import pet.modern_settings_dialog as settings_mod  # noqa: E402
import pet.settings_pet_controls as pet_controls  # noqa: E402
from pet import settings_default_marks  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.features import FEATURES  # noqa: E402
from pet.modern_settings_dialog import SettingRow  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "mixed_cross_screen"
CONFIG_KEY = "allow_cross_screen_mixed_dpr"


def _dialog(tmp_path, monkeypatch, *, overlay=True):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    monkeypatch.setattr(pet_controls, "_is_overlay_topology", lambda: overlay)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def test_the_row_is_gone_from_the_settings_page(tmp_path, monkeypatch):
    """设置页不再出现这一行——用户裁定它没有留下来的意义。"""
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        assert dialog.findChild(SettingRow, f"settingRow_{ROW_KEY}") is None, (
            "「混合缩放跨屏（试验）」这一行必须整个消失")
        assert not hasattr(dialog, "mixed_cross_screen_check"), (
            "控件也不许再构造（不留隐藏的活开关）")
    finally:
        dialog.close()


def test_the_parent_cross_screen_rows_are_untouched(tmp_path, monkeypatch):
    """父开关与它的尺寸策略二级行照旧在——删的是一个子项，不是整组。"""
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        assert dialog.findChild(SettingRow, "settingRow_cross_screen") is not None
        assert dialog.findChild(SettingRow, "settingRow_cross_screen_size_mode") is not None
    finally:
        dialog.close()


def test_no_row_registrations_survive_the_removal():
    """复位标记表 / 作用域标注表 / 说明常量都不许留下孤儿条目。"""
    assert ROW_KEY not in settings_default_marks._ROW_DEFAULT_PATHS
    assert ROW_KEY not in [row_key for row_key, _note in pet_controls.GLOBAL_SCOPE_ROWS]
    assert not hasattr(pet_controls, "MIXED_CROSS_SCREEN_HINT"), (
        "行都删了，说明文案不该再留一个没人读的常量")


def test_the_config_key_is_a_compat_key_without_any_authority():
    """键与出厂默认值保留（不丢旧用户的值），但它是兼容键：零读点、不再管能力。

    ``pet/features.py`` 与 ``pet/cross_screen/module.toml`` 把它登记在
    ``legacy_config_keys``，``pet/config.py`` 的出厂表与归一化照旧——旧配置里的
    ``false`` 原样留在盘上，下一次保存也不会被吃掉。
    """
    spec = FEATURES["cross_screen"]
    assert spec.legacy_config_keys == (CONFIG_KEY,)
    assert CONFIG_KEY not in spec.config_keys
    defaults = Config._initial_data()
    assert defaults[CONFIG_KEY] is False, "出厂默认值必须在（兼容键判据见活键测试）"
