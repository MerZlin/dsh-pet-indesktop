# -*- coding: utf-8 -*-
"""issue #400 设置页那一半：图标下拉如实显示、也不改写用户在配置里的图标值。

**缺陷**：设置页的「图标」下拉只有 ``auto`` + 10 个 emoji，而配置里的 ``icon``
可以是 ``img:<路径>`` 或裸图片路径（岛侧认这两种写法，见
``tests/test_island_icon.py``）。旧回填是 ``setCurrentData(str(icon))``——
``ModernSelect`` 找不到匹配项时**什么都不做**，控件停在第 0 项（``auto``）；
保存链又按 ``currentData()`` 回写 ⇒ 用户只要在设置页保存过一次，手写的图片图标
就被冲成 ``"auto"``。

**本文件的判据**（全部从设置窗的公开 seam 打，不断言私有调用顺序）：

1. 配置值是路径 → 下拉里出现并选中「自定义图片（当前设置）」合成项（它的 data 就是
   原值），控件文本写明「自定义」，``value()`` 与原值逐字相同 —— 这就是 P2-01：
   **看到的选中项**与**存的值**必须是同一个东西，否则 ``settings_default_marks``
   按 ``currentData()`` 比默认值也亮不起来；
2. 没动下拉 → 原值原样写回（``img:`` 与裸路径两种写法）；
3. 用户主动选了 emoji → 写 emoji；
4. 用户主动选了 ``auto`` → 写 ``auto``；
5. 从合成项切走再切回来 → 仍回到原路径（合成项留在项表里，data 是原值）；
6. 「已修改」标记按真实值亮灭：配置值是路径时亮，选回默认项后灭；
7. 不变性守卫：配置本来就是项内取值（``auto`` / emoji）时，项表与写回结果与旧行为逐字相同。

落盘判据一律取**重新从盘上读出来的配置**（设置页的写回面是 slot0 路由配置，
每宠键的真值在 ``config-slot-0.json``），不取宿主手里那个对象。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

import pet.modern_settings_dialog as settings_mod
from pet.config import Config
from pet.settings_domains.island_icon import ICON_CHOICES
from pet.settings_slot_config import route_settings_config
from pet.settings_widgets import SettingRow

app = QApplication.instance() or QApplication([])

#: 带 ``img:`` 前缀的图片图标（岛侧认的写法之一）。
IMG_ICON = "img:C:/pics/island-icon.png"
#: 裸图片路径（issue #400 报告者的原始填法）。
BARE_ICON = "C:/pics/island-icon.png"


def _config(base):
    """设置页拿到的配置面：slot0 身份经 ``SlotRoutedConfig`` 分流。"""
    return route_settings_config(Config(base=base, instance_id="slot-0"))


def _persist_icon(base, icon):
    """前置：把用户配置的图标真的写到盘上（模拟「用户手改过配置」）。"""
    config = _config(base)
    island = dict(config.get("dynamic_island") or {})
    island["icon"] = icon
    config.set("dynamic_island", island)
    assert config.save() is True


def _stored_icon(base):
    return _config(base).get("dynamic_island", {}).get("icon")


def _open_dialog(base, monkeypatch):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(_config(base), include_ai=True)


def _icon_row(dialog):
    row = dialog.findChild(SettingRow, "settingRow_dynamic_island_icon_value")
    assert row is not None, "图标行没建起来"
    return row


def _pick(select, data):
    """走真实下拉：打开弹窗 → 点中那一项（动作回调就是 ``setCurrentIndex``）。"""
    index = select.findData(data)
    assert index >= 0, f"下拉里没有 {data!r} 这一项"
    select.showPopup()
    app.processEvents()
    popup = select._popup
    assert popup is not None, "下拉弹窗没建起来"
    try:
        popup.actions()[index].trigger()
        app.processEvents()
    finally:
        popup.close()
        app.processEvents()


@pytest.mark.parametrize(
    "icon",
    [IMG_ICON, BARE_ICON],
    ids=["img-prefix", "bare-path"],
)
def test_path_value_is_shown_as_a_custom_item_and_saved_back(tmp_path, monkeypatch, icon):
    """配置值是图片路径：下拉显示并选中「自定义图片」合成项，保存原样写回。"""
    _persist_icon(tmp_path, icon)
    dialog = _open_dialog(tmp_path, monkeypatch)
    select = dialog.island_icon_select

    # P2-01：看到的选中项就是存的值（旧代码在这里显示 auto）
    assert select.currentData() == icon
    assert "自定义" in select.currentText()
    # 合成项文案比既有最长项长，控件宽度要装得下（自绘文本区不省略号、直接裁字）
    assert select.width() >= select.suggestedWidth()
    assert select.value() == icon

    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == icon
    dialog.close()
    app.processEvents()


def test_custom_item_comes_back_after_switching_away(tmp_path, monkeypatch):
    """从合成项切到 emoji，再切回合成项 → 仍回到原路径。"""
    _persist_icon(tmp_path, IMG_ICON)
    dialog = _open_dialog(tmp_path, monkeypatch)
    select = dialog.island_icon_select

    _pick(select, "🐳")
    assert select.value() == "🐳"
    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == "🐳"

    assert select.findData(IMG_ICON) >= 0, "切走之后合成项不该消失"
    _pick(select, IMG_ICON)
    assert select.value() == IMG_ICON
    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == IMG_ICON
    dialog.close()
    app.processEvents()


def test_picking_an_emoji_writes_the_emoji(tmp_path, monkeypatch):
    """用户主动选 emoji → 按他选的写（不许再写回记住的原值）。"""
    _persist_icon(tmp_path, IMG_ICON)
    dialog = _open_dialog(tmp_path, monkeypatch)

    _pick(dialog.island_icon_select, "🐳")
    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == "🐳"
    dialog.close()
    app.processEvents()


def test_picking_auto_writes_auto(tmp_path, monkeypatch):
    """用户主动选 auto → 写 auto（配置值是路径时控件停在合成项上，这是一次真实换项）。"""
    _persist_icon(tmp_path, IMG_ICON)
    dialog = _open_dialog(tmp_path, monkeypatch)
    assert dialog.island_icon_select.currentData() == IMG_ICON

    _pick(dialog.island_icon_select, "auto")
    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == "auto"
    dialog.close()
    app.processEvents()


def test_modified_mark_lights_for_a_path_value_and_clears_on_the_default(
    tmp_path, monkeypatch
):
    """「已修改」标记按真实值判定：路径 ≠ 默认 auto ⇒ 亮；选回 auto ⇒ 灭。"""
    _persist_icon(tmp_path, IMG_ICON)
    dialog = _open_dialog(tmp_path, monkeypatch)
    row = _icon_row(dialog)
    assert not row.modified_mark.isHidden(), "配置值是自定义图片，『已修改』必须亮"

    _pick(dialog.island_icon_select, "auto")
    assert row.modified_mark.isHidden(), "回到默认 auto 之后标记要灭"
    dialog.close()
    app.processEvents()


def test_modified_mark_stays_off_for_the_default_value(tmp_path, monkeypatch):
    """默认配置（auto）不出标记，也不出「改回默认」入口。"""
    dialog = _open_dialog(tmp_path, monkeypatch)
    row = _icon_row(dialog)
    assert row.modified_mark.isHidden()
    assert row.default_reset_button.isHidden()
    dialog.close()
    app.processEvents()


@pytest.mark.parametrize("icon", ["auto", "🐟"], ids=["auto", "emoji"])
def test_untouched_dropdown_keeps_values_that_are_listed(tmp_path, monkeypatch, icon):
    """不变性守卫：配置值本来就在项里时，项表与写回结果与旧行为逐字相同。"""
    _persist_icon(tmp_path, icon)
    dialog = _open_dialog(tmp_path, monkeypatch)
    select = dialog.island_icon_select

    # 项表一项没多：既有 11 项，当前项就是配置值本身
    assert select.count() == len(ICON_CHOICES)
    assert select.currentData() == icon

    assert dialog._write_config() is True
    assert _stored_icon(tmp_path) == icon
    dialog.close()
    app.processEvents()
