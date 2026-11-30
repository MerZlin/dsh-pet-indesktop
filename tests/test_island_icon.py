# -*- coding: utf-8 -*-
"""issue #400 回归：灵动岛左侧图标支持本地图片（圆形裁切 / 路径识别 / 失败回退）。

三条契约，全部用**真实** QPixmap/QPainter 出图后按像素断言（不是"分支被调过"）：

1. 自定义图片按**圆形**裁切显示（非方图先按短边中心裁成正方形，不拉扁）；
2. ``icon`` 值本身像路径（绝对路径 / 含分隔符）就按图片处理，不必写 ``img:`` 前缀
   ——否则它落进文字模式，``_icon_text()`` 取路径前 8 个字符，画出来就是 issue 里
   那个"蓝色圆里的字母头像"；
3. 文件不存在 / 不是图片 → **回退 auto 角色头像**（provider），不出现字母头像、
   不抛异常。``img:`` 失败原本返回 None（只画一个空底圈），同样是本 issue 的一半。

既有 ``auto`` 与 emoji/文字模式**一个像素都不许变**：``auto`` 不裁圆（角色头像自带
轮廓）、emoji 仍走 ``_icon_text()`` 且不回退 🐳（首次 emoji 绘制有一次性 +33.6MB
DirectWrite 字体栈税，见 ``dynamic_island._icon_text`` 的注释）。

路径判据**只有一份真源**：``pet/config.py::island_icon_looks_like_path``（Qt-free，
岛侧反向 import 它）。它同时是 ``_clean_dynamic_island_data`` 的归一化判据（裸路径
按 260 字符限长保留，不再被截到 8 字符）与岛侧"这是图片规格吗"的判据——两份实现的
风险是"配置层认了、岛侧不认"（或反过来），那会退化成字母头像。"裸路径识别"那条用例
用只实现 ``get`` 的配置替身喂未清洗的值，绕开归一化只测岛侧契约。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from pet.config import APP_DIR_NAME, Config
from pet.island.dynamic_island import DynamicIsland, _CAPSULE_HEIGHT, _CAPSULE_INSET
from tests.test_dynamic_island_revamp import _island, _solid_pixmap

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具/探针
class _RawIslandConfig:
    """只回吐**未清洗**的 ``dynamic_island`` 字典（绕过 Config 的 8 字符截断）。"""

    def __init__(self, data: dict) -> None:
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)

    def character_alias(self, character_id: str) -> str:
        """与 ``Config.character_alias`` 同形：没有别名就是空串。"""
        return ""


def _png(path: Path, color: str = "#ff0000", size: tuple[int, int] = (40, 40)) -> Path:
    pm = QPixmap(*size)
    pm.fill(QColor(color))
    assert pm.save(str(path)), f"写入测试图片失败：{path}"
    return path


def _banded_png(path: Path) -> Path:
    """100×50：两侧各 25px 蓝、中间 50px 红——用来区分"中心裁方"和"整张拉扁"。"""
    pm = QPixmap(100, 50)
    pm.fill(QColor("#0000ff"))
    painter = QPainter(pm)
    painter.fillRect(25, 0, 50, 50, QColor("#ff0000"))
    painter.end()
    assert pm.save(str(path))
    return path


def _argb(pm: QPixmap) -> QImage:
    return pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)


def _drop(island: DynamicIsland) -> None:
    island.hide()
    island.deleteLater()


# ---------------------------------------------------------------- 圆形裁切（像素）
def test_custom_image_is_circle_cropped(tmp_path):
    """``img:`` 真图：出 22×22，四角被裁掉（透明），圆心是图片本色。"""
    island = _island(tmp_path, icon=f"img:{_png(tmp_path / 'icon.png')}")
    try:
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and not pm.isNull(), "自定义图片没出图"
        assert (pm.width(), pm.height()) == (22, 22)
        img = _argb(pm)
        # 方图四角落在内切圆之外：必须透明（旧实现是整张缩放的方块，四角不透明）
        for x, y in ((0, 0), (21, 0), (0, 21), (21, 21)):
            assert img.pixelColor(x, y).alpha() == 0, f"({x},{y}) 没被圆形裁掉"
        center = img.pixelColor(11, 11)
        assert center.alpha() == 255 and center.red() > 200 and center.green() < 80, \
            "圆心的像素不是图片本色"
    finally:
        _drop(island)


def test_non_square_image_is_center_cropped_not_squashed(tmp_path):
    """非方图：按短边中心裁成正方形——两侧的蓝带被裁掉，只剩中间的红。"""
    island = _island(tmp_path, icon=f"img:{_banded_png(tmp_path / 'band.png')}")
    try:
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and not pm.isNull()
        assert (pm.width(), pm.height()) == (22, 22), "非方图没被中心裁成正方形"
        img = _argb(pm)
        assert img.pixelColor(0, 0).alpha() == 0
        # 圆内靠左右两侧的像素仍应为红（蓝带已被裁掉；整张拉扁会看到蓝）
        for x in (3, 11, 18):
            hit = img.pixelColor(x, 11)
            assert hit.alpha() == 255 and hit.red() > 200 and hit.blue() < 80, \
                f"x={x} 处出现了被拉进画面的蓝带（整张缩放而不是中心裁切）"
    finally:
        _drop(island)


# ---------------------------------------------------------------- 路径识别
def test_bare_absolute_path_is_treated_as_image(tmp_path):
    """不带 ``img:`` 的绝对路径同样按图片处理（issue #400 的原始填法）。"""
    png = _png(tmp_path / "icon.png")
    island = DynamicIsland(_RawIslandConfig({"dynamic_island": {
        "enabled": True, "show_icon": True, "show_name": True, "show_info": True,
        "info_mode": "time", "custom_text": "", "show_status": True,
        "style": "dark", "icon": str(png),
    }}))
    try:
        assert island._icon_image_mode() is True, "裸路径被当成文字图标了（会画字母头像）"
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and not pm.isNull(), "裸绝对路径没读到图片"
        assert _argb(pm).pixelColor(0, 0).alpha() == 0, "裸路径的图片没按圆形裁切"
    finally:
        _drop(island)


def test_empty_img_prefix_never_draws_letters(tmp_path):
    """退化值 ``img:``（路径为空）：仍算图片模式，只画底圈，不画字母头像。"""
    island = _island(tmp_path, icon="img:")
    try:
        assert island._icon_path() == ""
        assert island._icon_image_mode() is True
        assert island._icon_pixmap() is None
    finally:
        _drop(island)


def test_non_image_file_falls_back_to_auto_avatar(tmp_path):
    """不是图片（同名 .png 里是文本）：回退角色头像，不抛异常。"""
    bogus = tmp_path / "icon.png"
    bogus.write_text("这不是图片", encoding="utf-8")
    avatar = _solid_pixmap("#00ff00", 24)
    island = _island(tmp_path, icon=f"img:{bogus}")
    try:
        island.set_icon_provider(lambda: avatar)
        assert island._icon_pixmap() is avatar, "非图片文件没回退到角色头像"
        assert island._icon_img_failed is True
    finally:
        _drop(island)


def test_relative_path_resolves_against_assets_root(tmp_path, monkeypatch):
    """相对路径按 ``assets/`` 口径解析，根是用户数据目录（issue 复现的那一处）。"""
    from pet.island import dynamic_island as island_mod

    monkeypatch.setattr(island_mod, "_default_base", lambda: tmp_path)
    target = tmp_path / APP_DIR_NAME / "assets" / "island-icon.png"
    target.parent.mkdir(parents=True)
    _png(target)

    island = _island(tmp_path, icon="img:assets/island-icon.png")
    try:
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and not pm.isNull(), "相对 assets/ 路径没解析到"
        assert _argb(pm).pixelColor(0, 0).alpha() == 0
    finally:
        _drop(island)


def test_relative_path_falls_back_to_bundled_assets(tmp_path, monkeypatch):
    """用户数据目录里没有时退到随包 assets/（相对值前面的 ``assets/`` 只吃一层）。"""
    from pet.island import dynamic_island as island_mod

    monkeypatch.setattr(island_mod, "_default_base", lambda: tmp_path / "no-such-dir")
    shipped = tmp_path / "shipped_assets"
    shipped.mkdir()
    _png(shipped / "island-icon.png")
    monkeypatch.setattr(island_mod, "bundled_assets_root", lambda: shipped)

    island = _island(tmp_path, icon="img:assets/island-icon.png")
    try:
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and not pm.isNull(), "随包 assets/ 的候选没命中"
        assert _argb(pm).pixelColor(0, 0).alpha() == 0
    finally:
        _drop(island)


# ---------------------------------------------------------------- 失败回退
def test_broken_img_path_falls_back_to_auto_avatar(tmp_path):
    """``img:`` 指向不存在的文件 → 回退角色头像（旧行为：只剩一个空底圈）。"""
    avatar = _solid_pixmap("#ff0000", 32)
    island = _island(tmp_path, icon=f"img:{tmp_path / 'missing.png'}")
    try:
        island.show()
        island.set_icon_provider(lambda: avatar)
        assert island._icon_image_mode() is True, "失败后不许退化成文字/字母头像"
        assert island._icon_pixmap() is avatar, "img: 失败没回退到 auto 角色头像"
        assert island._icon_img_failed is True, "失败结果必须记住（免每帧碰磁盘）"
        img = _argb(island._content_cache())
        dpr = island.devicePixelRatioF()
        center = img.pixelColor(
            round((_CAPSULE_INSET + 13.0 + 13.0) * dpr),
            round(_CAPSULE_HEIGHT / 2.0 * dpr))
        assert center.alpha() > 200 and center.red() > 200, \
            "回退的角色头像没有真的画进底圈"
    finally:
        _drop(island)


def test_broken_img_path_without_avatar_draws_no_letters(tmp_path):
    """provider 未就绪时只画底圈——绝不回退成字母头像（也不碰 emoji 字体栈）。"""
    island = _island(tmp_path, icon=f"img:{tmp_path / 'missing.png'}")
    try:
        island.show()
        assert island._icon_pixmap() is None
        assert island._icon_image_mode() is True
        assert not island._content_cache().isNull()
    finally:
        _drop(island)


def test_config_bare_path_reaches_island_and_loads_image(tmp_path):
    """走真实 ``Config`` 的裸路径：值原样到岛侧，且真的按圆形图片画出来。

    归一化若把路径截成 8 字符（旧行为 ``C:\\Users``），岛侧只会回退角色头像——
    issue #400 用户看到的是"填了图却还是默认头像"。
    """
    png = _png(tmp_path / "icon.png")
    cfg = Config(base=tmp_path)
    cfg.set("dynamic_island", {"enabled": True, "show_icon": True, "icon": str(png)})
    avatar = _solid_pixmap("#00ff00", 32)
    island = DynamicIsland(cfg)
    try:
        island.set_icon_provider(lambda: avatar)
        assert island._icon_path() == str(png), "配置层把裸路径改写了"
        assert island._icon_image_mode() is True, "配置里的裸路径被当成文字图标了"
        pm = island._icon_pixmap()
        assert pm is not None and not pm.isNull(), "既没图也没头像：退化成字母头像了"
        assert pm is not avatar, "裸路径没读到文件，落到了角色头像"
        scaled = island._icon_pixmap_scaled(22)
        assert scaled is not None
        assert _argb(scaled).pixelColor(0, 0).alpha() == 0, "裸路径的图片没按圆形裁切"
    finally:
        _drop(island)


# ---------------------------------------------------------------- 既有模式不变
def test_auto_avatar_is_still_not_circle_cropped(tmp_path):
    """``auto`` 口径不变：角色头像整张缩放，四角保持不透明（不裁圆）。"""
    island = _island(tmp_path, icon="auto")
    try:
        island.set_icon_provider(lambda: _solid_pixmap("#ff0000", 32))
        pm = island._icon_pixmap_scaled(22)
        assert pm is not None and (pm.width(), pm.height()) == (22, 22)
        img = _argb(pm)
        for x, y in ((0, 0), (21, 0), (0, 21), (21, 21)):
            assert img.pixelColor(x, y).alpha() == 255, f"auto 头像的 ({x},{y}) 被裁掉了"
    finally:
        _drop(island)


def test_emoji_text_mode_is_unchanged(tmp_path):
    """emoji 仍是文字模式：不走图片路径、不读盘、仍取配置字符串本身。"""
    island = _island(tmp_path, icon="🐟")
    try:
        assert island._icon_image_mode() is False
        assert island._icon_pixmap() is None
        assert island._icon_text() == "🐟"
    finally:
        _drop(island)


# ---------------------------------------------------------------- 归一化（#400 收口）
def _predicate():
    """``pet/config.py`` 那份唯一的路径判据（Qt-free 纯函数）。"""
    from pet.config import island_icon_looks_like_path

    return island_icon_looks_like_path


def _icon_after_set(tmp_path, icon, name="cfg"):
    cfg = Config(base=tmp_path / name)
    cfg.set("dynamic_island", {"enabled": True, "icon": icon})
    return cfg.get("dynamic_island")["icon"]


def test_config_keeps_bare_path_intact(tmp_path):
    """裸路径（盘符绝对形式）归一化后**原样**保留，不再截到 8 字符。"""
    raw = r"C:\Users\me\island-icon.png"
    assert _icon_after_set(tmp_path, raw) == raw, "配置层把裸路径截断/改写了"

    forward = "C:/Users/me/island-icon.png"
    assert _icon_after_set(tmp_path, forward, "cfg2") == forward

    unc = r"\\server\share\island-icon.png"
    assert _icon_after_set(tmp_path, unc, "cfg3") == unc


def test_config_keeps_bare_image_filename(tmp_path):
    """无分隔符、只有图片扩展名的裸值也算路径（相对 ``assets/`` 口径可解析）。"""
    assert _icon_after_set(tmp_path, "island-icon.PNG") == "island-icon.PNG"
    assert _icon_after_set(tmp_path, "assets/island-icon.webp", "cfg2") == "assets/island-icon.webp"


def test_config_truncates_overlong_bare_path_at_260(tmp_path):
    """限长与既有 ``img:`` 分支一致：260 字符，不按 8 截。"""
    long_path = "C:/" + "a" * 300 + ".png"
    assert len(long_path) > 260
    assert _icon_after_set(tmp_path, long_path) == long_path[:260]


def test_config_auto_and_img_prefix_are_unchanged(tmp_path):
    """``auto``（含空值兜底）与 ``img:`` 分支逐字节不变。"""
    assert _icon_after_set(tmp_path, "auto") == "auto"
    assert _icon_after_set(tmp_path, "   ", "cfg2") == "auto"
    assert _icon_after_set(tmp_path, "", "cfg3") == "auto"
    assert _icon_after_set(tmp_path, "img:C:/pics/fish.png", "cfg4") == "img:C:/pics/fish.png"
    img_long = "img:" + "a" * 400
    assert _icon_after_set(tmp_path, img_long, "cfg5") == img_long[:260]


def test_config_emoji_and_text_still_truncate_to_eight(tmp_path):
    """emoji / 文字模式**一个字节都不许变**：仍截 8 字符，不卷进图片模式。"""
    emoji = "🐳🐟🐠🦈🐬🐙🦀🐡🦑"
    assert _icon_after_set(tmp_path, emoji) == emoji[:8]
    assert _icon_after_set(tmp_path, "🐳", "cfg2") == "🐳"
    assert _icon_after_set(tmp_path, "abcdefghij", "cfg3") == "abcdefgh"
    assert _icon_after_set(tmp_path, "12:30", "cfg4") == "12:30"


def test_island_icon_path_predicate_recognises_only_paths():
    """判据本身：盘符 / UNC / 分隔符 / 图片扩展名算路径；auto、emoji、短文本不算。"""
    pred = _predicate()
    for yes in (
        r"C:\Users\me\island-icon.png",
        "C:/pics/a.png",
        r"\\server\share\a.png",
        "//server/share/a.png",
        "/home/me/a.png",
        "\\pics\\a.png",
        "assets/island-icon.png",
        "island-icon.png",
        "island-icon.JPEG",
    ):
        assert pred(yes) is True, f"没认出路径：{yes!r}"
    for no in ("", "auto", "🐳", "🐟", "abc", "hello world", "12:30", "a:b"):
        assert pred(no) is False, f"把非路径卷进图片模式了：{no!r}"


def test_island_icon_predicate_has_exactly_one_source():
    """判据只有一份真源：岛侧不再自带实现，直接用 ``pet/config.py`` 那个函数。"""
    from pet import config as config_mod
    from pet.island import dynamic_island as island_mod

    assert not hasattr(island_mod, "_looks_like_icon_path"), "岛侧还留着第二份判据"
    assert island_mod.island_icon_looks_like_path is config_mod.island_icon_looks_like_path
