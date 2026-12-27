# -*- coding: utf-8 -*-
"""透明留白裁切只有一个实现，三条产品路径同口径（offscreen）。

结构审计 P1-4（2026-11-26）之前 ``PetWindow._crop_icon_pixmap`` 与
``overlay_shell._crop_icon_pixmap`` 是两份逐行相同的实现（alpha mask 边界 → 裁剪
→ 等比 ``SmoothTransformation``）。收敛到 ``pet/icon_pixmap.py`` 之后这里钉五件事：

1. 共享函数自己的判据，包括那条**有意保留的旧口径**「边界无效就不裁」：全透明帧
   得到等比缩小的透明 pixmap、空 pixmap 得到空 pixmap（调用方正是靠这一点判断
   帧就绪）；
2. 托盘/菜单（``PetWindow.icon_pixmap``）与托盘/灵动岛（``OverlayShell.icon_pixmap``）
   对同一张带透明边的帧给出**逐像素相同**的图标；
3. 两条路径都真的经过共享函数——否则第 2 条只是两次巧合碰在一起；
4. ``cropped_alpha_bounds`` 这一个**只裁不缩放**的原语（2026-11-26 第三份副本收敛）：
   裁的边界、像素来源、「边界无效就不裁」、DPR 原样带过，四条都归它；
5. 菜单槽位（``fitted_pet_pixmap_icon``）也**只共用这一步**——它的缩放是按槽位
   重画的（DPR 画布 + 4% 外扩 + 0.2 px 上移），不经过 ``scaled()``，所以它挡住的
   是"再长出第四份裁切"，不是"要不要统一缩放"。

纪律：offscreen 真 QApplication；假屏/假 sprite/假库沿用 ``tests/test_overlay_shell``
的装配（不复制那份实现），不 sleep、不赌时序。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QBitmap, QColor, QImage, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QMenu

from pet import overlay_shell as overlay_shell_mod
from pet import window as window_mod
from pet.context_menus import icons as menu_icons_mod
from pet.context_menus.menu_styles.modern import apply_modern_menu_style
from pet.icon_pixmap import cropped_alpha_bounds, cropped_icon_pixmap
from tests.test_overlay_shell import _make_shell

app = QApplication.instance() or QApplication([])

_CANVAS = (200, 100)
_SUBJECT = QRect(50, 0, 100, 100)  # 方角色 + 左右各 50px 透明留白


def _alpha_bounds(pm: QPixmap) -> QRect:
    return QRegion(QBitmap.fromImage(pm.toImage().createAlphaMask())).boundingRect()


def _framed_pixmap(subject: QRect = _SUBJECT) -> QPixmap:
    """宽画布 + 居中方角色（只有真裁切才能把它变成正方形图标）。"""
    img = QImage(_CANVAS[0], _CANVAS[1], QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    for x in range(subject.width()):
        for y in range(subject.height()):
            painter.fillRect(
                QRect(subject.x() + x, subject.y() + y, 1, 1),
                QColor((x * 7) % 256, (y * 11) % 256, 90),
            )
    painter.end()
    return QPixmap.fromImage(img)


class _FrameHost:
    """``PetWindow.icon_pixmap`` 的宿主替身：只提供它读的那三个属性。"""

    idle = None
    lib = None


def test_crop_turns_a_wide_canvas_into_a_square_icon():
    """裁切真的生效：200×100 画布里的 100×100 角色 → 64×64（不裁只会得到 64×32）。"""
    frame = _framed_pixmap()
    uncropped = frame.scaled(
        64, 64, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)

    icon = cropped_icon_pixmap(frame, 64)

    assert (uncropped.width(), uncropped.height()) == (64, 32)
    assert (icon.width(), icon.height()) == (64, 64)
    assert not icon.isNull()


def test_invalid_bounds_keep_the_whole_canvas():
    """边界无效（全透明帧 / 空图）不裁——旧口径，调用方靠非 null 判断帧就绪。"""
    blank = QPixmap(*_CANVAS)
    blank.fill(Qt.GlobalColor.transparent)
    assert not _alpha_bounds(blank).isValid()

    scaled = cropped_icon_pixmap(blank, 64)
    assert not scaled.isNull()
    assert (scaled.width(), scaled.height()) == (64, 32)

    null_icon = cropped_icon_pixmap(QPixmap(), 64)
    assert null_icon.isNull()


def test_alpha_128_is_the_crop_threshold():
    """掩码阈值是 createAlphaMask 的默认值：alpha=127 不进边界、128 进。"""
    faint = QImage(*_CANVAS, QImage.Format.Format_ARGB32)
    faint.fill(QColor(10, 20, 30, 127))
    painter = QPainter(faint)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.fillRect(QRect(80, 40, 20, 20), QColor(10, 20, 30, 128))
    painter.end()

    assert _alpha_bounds(QPixmap.fromImage(faint)) == QRect(80, 40, 20, 20)


def test_crop_primitive_crops_to_the_alpha_bounds_without_scaling():
    """``cropped_alpha_bounds`` 只裁不缩放：200×100 画布里的 100×100 角色 → 100×100。"""
    frame = _framed_pixmap()

    cropped = cropped_alpha_bounds(frame)

    assert (cropped.width(), cropped.height()) == (_SUBJECT.width(), _SUBJECT.height())
    # 像素就是画布上那块角色本身（不是重画、不是缩放过的）
    assert (
        cropped.toImage().constBits().tobytes()
        == frame.toImage().copy(_SUBJECT).constBits().tobytes()
    )


def test_crop_primitive_keeps_the_canvas_when_bounds_are_invalid():
    """全透明帧 / 空图：共享判据是「不裁」，尺寸与像素都不动。"""
    blank = QPixmap(*_CANVAS)
    blank.fill(Qt.GlobalColor.transparent)
    assert not _alpha_bounds(blank).isValid()

    kept = cropped_alpha_bounds(blank)
    assert (kept.width(), kept.height()) == _CANVAS
    assert kept.toImage().constBits().tobytes() == blank.toImage().constBits().tobytes()

    assert cropped_alpha_bounds(QPixmap()).isNull()


def test_crop_primitive_keeps_the_source_device_pixel_ratio():
    """裁完仍带源的 DPR：抹平 DPR 是调用方的事，不是共享原语偷偷做的事。"""
    frame = _framed_pixmap()
    frame.setDevicePixelRatio(2.0)

    assert cropped_alpha_bounds(frame).devicePixelRatio() == 2.0


def test_menu_slot_icon_shares_only_the_crop_step(monkeypatch):
    """菜单槽位头像走同一个「裁」，但缩放仍是它自己的槽位画法（不经过 ``scaled()``）。"""
    seen: list[QPixmap] = []

    def _spy(pm):
        seen.append(pm)
        return cropped_alpha_bounds(pm)

    monkeypatch.setattr(menu_icons_mod, "cropped_alpha_bounds", _spy)

    menu = QMenu()
    apply_modern_menu_style(menu)
    rendered = menu_icons_mod.fitted_pet_pixmap_icon(menu, _framed_pixmap()).pixmap(18, 18)

    assert len(seen) == 1
    # 顺序是判据：帧上残留的 Retina 元数据必须先抹平，再交给共享裁切
    # （否则 32 px 的源会被当成 16 逻辑 px，就是"头像很小"那次的成因）。
    assert seen[0].devicePixelRatio() == 1.0
    assert (rendered.width(), rendered.height()) == (18, 18)
    menu.close()
    app.processEvents()


def test_window_and_overlay_paths_agree_pixel_for_pixel():
    """同一张带透明边的帧：两条产品路径的尺寸、alpha 边界与像素逐一相同。"""
    frame = _framed_pixmap()

    host = _FrameHost()
    host._frame_pixmap = frame
    from_window = window_mod.PetWindow.icon_pixmap(host, 48)

    shell, _, _ = _make_shell()
    shell.sprite._pixmap = frame
    from_overlay = shell.icon_pixmap(48)

    assert not from_window.isNull() and from_overlay is not None
    window_image, overlay_image = from_window.toImage(), from_overlay.toImage()
    assert (from_window.width(), from_window.height()) == (
        from_overlay.width(), from_overlay.height())
    assert _alpha_bounds(from_window) == _alpha_bounds(from_overlay)
    assert window_image.constBits().tobytes() == overlay_image.constBits().tobytes()


def test_both_call_sites_delegate_to_the_shared_function(monkeypatch):
    """两条路径都经过 ``pet.icon_pixmap.cropped_icon_pixmap``（防止再长回第二份）。"""
    calls: list[tuple[str, int]] = []

    def _record(owner: str):
        def _spy(pm, size):
            calls.append((owner, size))
            return cropped_icon_pixmap(pm, size)

        return _spy

    monkeypatch.setattr(window_mod, "cropped_icon_pixmap", _record("window"))
    monkeypatch.setattr(overlay_shell_mod, "cropped_icon_pixmap", _record("overlay"))

    frame = _framed_pixmap()
    host = _FrameHost()
    host._frame_pixmap = frame
    window_mod.PetWindow.icon_pixmap(host, 32)

    shell, _, _ = _make_shell()
    shell.sprite._pixmap = frame
    shell.icon_pixmap(32)

    assert calls == [("window", 32), ("overlay", 32)]
