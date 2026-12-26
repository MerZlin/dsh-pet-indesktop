# -*- coding: utf-8 -*-
"""跨屏尺寸策略（4.5 小项）：配置迁移、二级行显隐、持久化、搜索。

## 契约

1. **新装默认「保持大小」**；**升级用户缺键迁移成「跟随缩放」**（不静默改老用户）；
   已有键一律不动；脏值落回「保持大小」。
2. 设置页：主开关是「允许桌宠跨屏」不变；尺寸选择是它**下方缩进的二级行**
   （``settingRow_cross_screen_size_mode``），父开关关掉时**整行隐藏**，打开时出现；
   关闭→保存→重开→再打开，选择被记住（保存写在同一个 ``_write_config``）。
3. 尺寸选择的持久化 owner 只有主配置 ``cross_screen_size_mode``；右键菜单不复制
   这份状态（没有任何菜单动作引用它）。
4. 搜索能命中这一行（``settings_search`` 按行键与标签建索引）。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import pet.modern_settings_dialog as settings_mod  # noqa: E402
import pet.settings_pet_controls as pet_controls  # noqa: E402
import pet.settings_search as search_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.modern_settings_dialog import SettingRow  # noqa: E402

app = QApplication.instance() or QApplication([])

ROW_KEY = "cross_screen_size_mode"


def _write_config_file(tmp_path, payload: dict) -> None:
    target = tmp_path / "dsh-pet-standalone"
    target.mkdir(parents=True, exist_ok=True)
    (target / "config.json").write_text(json.dumps(payload), encoding="utf-8")


def _dialog(tmp_path, monkeypatch, *, overlay=True):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    monkeypatch.setattr(pet_controls, "_is_overlay_topology", lambda: overlay)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def _row(dialog):
    row = dialog.findChild(SettingRow, f"settingRow_{ROW_KEY}")
    assert row is not None, "跨屏尺寸策略必须有一行（父开关下的二级行）"
    return row


# ---------------------------------------------------------------- 1. 配置迁移
def test_fresh_install_defaults_to_keep(tmp_path):
    """新装（没有任何配置文件）→ 保持大小。"""
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "keep"


def test_upgrade_without_key_migrates_to_follow(tmp_path):
    """升级用户（盘上已有配置、缺这个键）→ 跟随缩放（不静默改观感）。"""
    _write_config_file(tmp_path, {"version": 4, "scale": 0.72})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "follow"


def test_existing_key_is_never_rewritten(tmp_path):
    """已经有这个键（用户选过）→ 一律不动。"""
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": "keep"})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "keep"
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": "follow"})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "follow"


def test_dirty_value_falls_back_to_keep(tmp_path):
    """脏值（拼错/旧类型）落回出厂默认，不抛错。"""
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": "KEEP-ish"})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "keep"
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": 3})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "keep"
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": " FOLLOW "})
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "follow"


def test_migration_is_persisted_by_natural_save(tmp_path):
    """迁移值会在下一次自然 save 落盘（基线被摘掉，差异非零）。"""
    _write_config_file(tmp_path, {"version": 4, "scale": 0.72})
    cfg = Config(base=tmp_path)
    assert cfg.get("cross_screen_size_mode") == "follow"
    cfg.set("scale", 0.8)
    assert cfg.save() is True
    raw = json.loads((tmp_path / "dsh-pet-standalone" / "config.json").read_text(encoding="utf-8"))
    assert raw.get("cross_screen_size_mode") == "follow", "迁移值必须随下一次保存落盘"


# ---------------------------------------------------------------- 2. 行显隐与缩进
def test_row_is_indented_child_of_cross_screen(tmp_path, monkeypatch):
    """二级行：打了 childSetting 标记，且左缩进比父行多（不是同一层级的并列行）。"""
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        parent = dialog.findChild(SettingRow, "settingRow_cross_screen")
        child = _row(dialog)
        assert parent is not None
        assert child.property("childSetting") is True
        assert child.layout().contentsMargins().left() > parent.layout().contentsMargins().left()
    finally:
        dialog.close()


def test_row_hidden_when_parent_switch_is_off(tmp_path, monkeypatch):
    """父开关关着 → 尺寸行整行隐藏；打开 → 出现。"""
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        row = _row(dialog)
        dialog.cross_screen_check.setChecked(False)
        app.processEvents()
        assert row.isHidden() is True, "关掉跨屏时尺寸控件必须完全隐藏"
        dialog.cross_screen_check.setChecked(True)
        app.processEvents()
        assert row.isHidden() is False
    finally:
        dialog.close()


# ---------------------------------------------------------------- 3. 持久化与记忆
def test_selection_persists_and_is_remembered_after_toggle(tmp_path, monkeypatch):
    """选「跟随缩放」→ 保存 → 关掉再打开 → 仍是这一项（关闭记不住就说明状态丢了）。"""
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        select = dialog.cross_screen_size_mode_select
        dialog.cross_screen_check.setChecked(True)
        index = next(i for i in range(select.count())
                     if select.itemData(i) == "follow")
        select.setCurrentIndex(index)
        assert dialog._write_config() is True
    finally:
        dialog.close()

    cfg = Config(base=tmp_path)
    assert cfg.get("cross_screen_size_mode") == "follow"

    reopened = _dialog(tmp_path, monkeypatch)
    try:
        select = reopened.cross_screen_size_mode_select
        assert select.currentData() == "follow", "重开设置必须回显上次选择"
        # 关掉父开关再打开：选择不许被重置
        reopened.cross_screen_check.setChecked(False)
        app.processEvents()
        reopened.cross_screen_check.setChecked(True)
        app.processEvents()
        assert select.currentData() == "follow", "关闭再打开必须记住选择"
    finally:
        reopened.close()


def test_hidden_row_still_writes_its_value(tmp_path, monkeypatch):
    """父开关关着时保存：尺寸策略仍原样写回（不因为隐藏就被重置成默认）。"""
    _write_config_file(tmp_path, {"version": 4, "cross_screen_size_mode": "follow"})
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        dialog.cross_screen_check.setChecked(False)
        assert dialog._write_config() is True
    finally:
        dialog.close()
    assert Config(base=tmp_path).get("cross_screen_size_mode") == "follow"


# ---------------------------------------------------------------- 4. 搜索与去重
def test_search_reaches_the_parent_not_the_hidden_child(tmp_path, monkeypatch):
    """搜索口径：**父行可搜，二级行不进候选**。

    为什么不是"搜到子行再展开"：这一行的显隐由父开关的**取值**决定，搜索既不能靠
    展开折叠组让它出现，也不该替用户打开父开关（那等于悄悄改设置）。所以搜「跨屏」
    落到「允许桌宠跨屏」这一行；子行不进候选集。
    """
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        dialog.cross_screen_check.setChecked(True)
        app.processEvents()
        rows = dialog.findChildren(SettingRow)
        hits = search_mod.find_matches(rows, "跨屏")
        names = [row.objectName() for row in hits]
        assert "settingRow_cross_screen" in names, "父开关必须可搜"
        assert f"settingRow_{ROW_KEY}" not in names, (
            "二级行由父开关取值决定显隐，不进搜索候选（否则回车会跳到看不见的行）")
    finally:
        dialog.close()


def test_context_menu_does_not_duplicate_the_setting():
    """右键菜单不复制这份状态：没有任何菜单动作引用这个配置键。"""
    from pet.context_menus.registry import MENU_ACTIONS

    # 注册表里没有任何动作的 id/标签提到尺寸策略（菜单不复制这份状态）。
    # 动作 id 表本身是纯数据，不构造菜单、不依赖宿主对象。
    actions = getattr(MENU_ACTIONS, "_actions", None) or {}
    names = {str(key) for key in actions}
    assert "cross_screen_size_mode" not in names
    assert not any("size_mode" in name for name in names)


# ---------------------------------------------------------------- 行为面（2026-11-30 收口）
#
# 上面那些用例只验"配置怎么读写、行怎么显示"。keep / follow 的**行为**此前一条都没有，
# 于是"设置写对了、跨屏时却仍跟随缩放"这种缺陷只能靠用户实机发现。
#
# 这里钉住两点：① 换算必须用**跨屏前那块屏**的 DPR；② follow 一律不动 scale。
# 为什么不能用 `sprite.dpr`：壳在拖拽过程中已经按"这只此刻所在屏"喂过它，过缝之后那个
# 字段就是**新屏**的值，`旧/新` 恒为 1，keep 会静默失效（实机症状正是"保持大小没作用"）。

def _fake_screen(dpr: float):
    class _Screen:
        def devicePixelRatio(self) -> float:
            return dpr

    return _Screen()


def _size_mode_shell(source, mode: str = "keep"):
    import types as _types

    from pet.overlay_shell import OverlayShell

    shell = _types.SimpleNamespace()
    shell._cross_screen_size_mode = lambda: mode
    shell._screen_of_sprite = lambda _sprite: source
    shell._apply_keep_size_scale = _types.MethodType(
        OverlayShell._apply_keep_size_scale, shell)
    return shell


def test_keep_size_uses_the_source_screen_not_the_already_fed_dpr():
    import types as _types

    from pet.overlay_shell import OverlayShell

    source = _fake_screen(1.0)
    target = _fake_screen(2.0)
    shell = _size_mode_shell(source)
    # 真实时序：过缝之后 sprite.dpr 已被目标窗喂成 2.0
    sprite = _types.SimpleNamespace(scale=1.0, dpr=2.0)

    changed = OverlayShell._apply_cross_screen_size_mode(
        shell, sprite, target, source=source)

    assert changed is True, "keep 必须动手（不能因为 sprite.dpr 已是新值就放弃）"
    assert abs(sprite.scale - 0.5) < 1e-6, "物理尺寸不变 ⇒ scale 乘 旧DPR/新DPR = 0.5"
    assert abs(sprite._size_mode_dpr - 2.0) < 1e-9


def test_keep_size_is_idempotent_for_the_same_target_dpr():
    import types as _types

    from pet.overlay_shell import OverlayShell

    source = _fake_screen(1.0)
    target = _fake_screen(2.0)
    shell = _size_mode_shell(source)
    sprite = _types.SimpleNamespace(scale=1.0, dpr=2.0)

    OverlayShell._apply_cross_screen_size_mode(shell, sprite, target, source=source)
    first = sprite.scale
    again = OverlayShell._apply_cross_screen_size_mode(
        shell, sprite, target, source=source)

    assert again is False, "同一个目标 DPR 不许重复缩放"
    assert abs(sprite.scale - first) < 1e-9


def test_follow_mode_never_touches_scale():
    import types as _types

    from pet.overlay_shell import OverlayShell

    source = _fake_screen(1.0)
    target = _fake_screen(2.0)
    shell = _size_mode_shell(source, mode="follow")
    sprite = _types.SimpleNamespace(scale=1.0, dpr=1.0)

    changed = OverlayShell._apply_cross_screen_size_mode(
        shell, sprite, target, source=source)

    assert changed is False
    assert sprite.scale == 1.0
