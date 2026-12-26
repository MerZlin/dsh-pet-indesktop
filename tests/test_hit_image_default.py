# -*- coding: utf-8 -*-
"""C3D：命中图**默认**走零拷贝所有权路径（`HIT_IMAGE_TAKE_OWNERSHIP = True`）。

C1 把「命中图直接持有当前帧图像 / 每帧 `img.copy()`」做成了一个开关，默认关；
C3 的真实事件循环剖析（`c4-real-loop-profile.json`）显示主线程 `_hit_image_for`
的 `img.copy()` 约占 5.3% 主线程 CPU。本文件把默认翻到**零拷贝**，并钉住四条：

1. **默认值**：`pet_sprite.HIT_IMAGE_TAKE_OWNERSHIP is True`；
2. **alpha 位一致**：同一帧在 copy / alias 两模式下，`alpha_at` 网格采样
   （32×18 + 四角 + 四边中点）**逐点相同**——镜像/缩放两种变换各测一遍；
3. **只读不变**：默认（alias）模式下命中图**就是**解码源那一张图（同一对象 /
   同一 `cacheKey()`），且重建、绘制、命中采样之后源图内容与 `cacheKey()` 不变
   （没有任何原地写触发 Qt 的写时复制）；
4. **变换路径不别名**：镜像 / 缩放 / 格式转换发生时，命中图必须与解码源**不同缓冲**
   （变换本来就会生成新图，别名只在"无变换、直接就是源帧"时生效）。

纪律（AGENTS.md 时序测试）：全部同步直调 `_rebuild_pixmap()` / `paint()`，
不启动 QTimer、不 sleep；素材是测试内 QImage 现场画的带 alpha 图案。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from pet import pet_sprite as sprite_mod
from pet import catalog
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

SRC_W, SRC_H = catalog.CANVAS_W, catalog.CANVAS_H   # 640 × 360
GRID_X, GRID_Y = 32, 18


class FakeClip(QObject):
    """返回一张带 alpha 变化的固定帧（帧号可改，用来触发重建）。"""

    frameChanged = Signal(int)

    def __init__(self, image):
        super().__init__()
        self.image = image
        self.frame = 0

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def frameCount(self):
        return 1

    def start(self):
        return True

    def stop(self):
        pass

    def jumpToFrame(self, _index):
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class FakeLibrary:
    no_mirror: set[str] = set()

    def __init__(self, clip):
        self._clip = clip

    def movie(self, _name, **_kw):
        return self._clip


def _patterned_image(fmt=QImage.Format.Format_ARGB32_Premultiplied,
                     w=SRC_W, h=SRC_H):
    """四象限 + 斜对角镂空的 alpha 图案：覆盖不透明、半透明、全透明与边缘。"""
    img = QImage(w, h, fmt)
    img.fill(Qt.GlobalColor.transparent)
    for y in range(h):
        for x in range(w):
            # 左半不透明、右上 1/4 半透明、右下 1/4 全透明；再挖一条对角斜带
            if (x + y) % 97 == 0:
                alpha = 0
            elif x < w // 2:
                alpha = 255
            elif y < h // 2:
                alpha = 128
            else:
                alpha = 0
            img.setPixel(x, y, (alpha << 24) | ((x * 7) & 0xFF) << 16
                         | ((y * 5) & 0xFF) << 8 | 0x33)
    return img


def _sprite(image=None, *, facing="left", scale=1.0, dpr=1.0):
    clip = FakeClip(image if image is not None else _patterned_image())
    sprite = PetSprite(FakeLibrary(clip), pos=QPointF(0, 0), scale=scale)
    sprite.facing = facing
    sprite.set_dpr(dpr)
    assert sprite.bind_clip("idle") is True
    return sprite, clip


def _grid_points(sprite) -> list[QPoint]:
    """32×18 网格 + 四角 + 四边中点（局部逻辑坐标）。"""
    rect = sprite.rect()
    w, h = rect.width(), rect.height()
    points: list[QPoint] = []
    for j in range(GRID_Y):
        y = round(j * (h - 1) / (GRID_Y - 1))
        for i in range(GRID_X):
            points.append(QPoint(round(i * (w - 1) / (GRID_X - 1)), y))
    for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
                 (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)):
        points.append(QPoint(x, y))
    return points


def _alpha_grid(sprite) -> list[int]:
    sprite._rebuild_pixmap()
    return [sprite.alpha_at(p) for p in _grid_points(sprite)]


# ---------------------------------------------------------------- 1. 默认值
def test_default_takes_ownership():
    """C3D：默认启用零拷贝（命中图直接持有当前帧图像）。"""
    assert sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP is True, (
        "C3D 要求默认走 C1 的零拷贝路径；C2 的 frame_cache 只读契约、"
        "解码侧只替换不原地写、sprite 只读命中图三条已经守住")


# ------------------------------------------------------- 2. alpha 位逐点一致
@pytest.mark.parametrize(("facing", "scale"), [
    ("left", 1.0),      # 无变换：alias 直接命中源帧
    ("right", 1.0),     # 镜像
    ("left", 0.5),      # 缩放
    ("right", 0.5),     # 镜像 + 缩放
])
def test_alpha_grid_identical_between_modes(monkeypatch, facing, scale):
    """同一帧、同一配置下，copy / alias 两种所有权路径的 alpha 采样逐点相同。"""
    image = _patterned_image()

    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    alias_sprite, _ = _sprite(image, facing=facing, scale=scale)
    alias_grid = _alpha_grid(alias_sprite)

    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", False)
    copy_sprite, _ = _sprite(image, facing=facing, scale=scale)
    copy_grid = _alpha_grid(copy_sprite)

    assert len(alias_grid) == GRID_X * GRID_Y + 8
    assert alias_grid == copy_grid, (
        f"facing={facing} scale={scale} 两种路径 alpha 不一致："
        f"首个差异点 {next((i for i, (a, b) in enumerate(zip(alias_grid, copy_grid)) if a != b), None)}")

    # 采样点里必须真的包含"透明 / 半透明 / 不透明"三类，否则这条用例没考到东西
    levels = {a for a in alias_grid}
    assert 0 in levels and 255 in levels, f"采样未覆盖透明与不透明：{sorted(levels)[:5]}…"
    assert any(0 < a < 255 for a in levels), "采样未覆盖半透明"


def test_alpha_grid_identity_proves_no_visual_change(monkeypatch):
    """同一张图在两种模式下共享同一份像素时，采样结果必须完全相同（位一致）。"""
    image = _patterned_image()
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    sprite, _ = _sprite(image)
    grid_after_alias = _alpha_grid(sprite)

    # 直接按物理像素复核一遍：alpha 字节与源图逐点一致
    hit = sprite._hit_image
    assert hit.width() == image.width() and hit.height() == image.height()
    for p in _grid_points(sprite)[:64]:
        px = min(image.width() - 1, max(0, p.x()))
        py = min(image.height() - 1, max(0, p.y()))
        assert (hit.pixel(px, py) >> 24) & 0xFF == (image.pixel(px, py) >> 24) & 0xFF
    assert grid_after_alias  # 非空


# ---------------------------------------------------------------- 3. 只读不变
def test_default_hit_image_is_the_decoded_frame_itself():
    """默认（alias）模式 + 无变换：命中图**就是**解码源那一张图（同一缓冲）。"""
    image = _patterned_image()
    sprite, clip = _sprite(image, facing="left", scale=1.0)
    assert sprite._rebuild_pixmap() is True

    assert sprite._hit_image is image, (
        "无变换时命中图必须直接持有源帧（零拷贝），实际拿到了另一个对象")
    assert sprite._hit_image.cacheKey() == image.cacheKey(), (
        "命中图与源帧必须共享同一像素缓冲")


def test_source_image_is_never_written():
    """命中图只读：重建、绘制、命中采样都不改源图内容与 cacheKey。"""
    image = _patterned_image()
    probes = [(0, 0), (10, 10), (SRC_W // 2, SRC_H // 2),
              (SRC_W - 1, SRC_H - 1), (SRC_W // 3, SRC_H // 7)]
    before_pixels = [image.pixel(x, y) for x, y in probes]
    before_key = image.cacheKey()
    before_bytes = bytes(image.constBits()) if hasattr(image, "constBits") else None

    sprite, clip = _sprite(image, facing="left", scale=1.0)
    sprite._rebuild_pixmap()
    _alpha_grid(sprite)

    canvas = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)          # 真实绘制：QPixmap.fromImage + drawPixmap
        sprite.paint(painter)          # 签名不变：走快路径
    finally:
        painter.end()

    clip.frame = 1                     # 换帧号触发重建（源对象不变）
    sprite._rebuild_pixmap()
    assert sprite._hit_image is image, "重建后仍应直接持有同一张源帧"

    assert [image.pixel(x, y) for x, y in probes] == before_pixels, (
        "源图像素被改写了（命中图必须只读）")
    assert image.cacheKey() == before_key, (
        "源图 detach 了（cacheKey 变化 = 有人写过共享缓冲）")
    if before_bytes is not None:
        assert bytes(image.constBits()) == before_bytes


# ------------------------------------------------------ 4. 变换路径不别名
@pytest.mark.parametrize(("facing", "scale", "fmt", "why"), [
    ("right", 1.0, QImage.Format.Format_ARGB32_Premultiplied, "镜像"),
    ("left", 0.5, QImage.Format.Format_ARGB32_Premultiplied, "缩放"),
    ("left", 1.0, QImage.Format.Format_ARGB32, "格式转换"),
])
def test_transform_paths_do_not_alias_source(monkeypatch, facing, scale, fmt, why):
    """有变换时命中图必须是新图（不引用解码源缓冲）——这本来就更安全。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    image = _patterned_image(fmt=fmt)
    sprite, _ = _sprite(image, facing=facing, scale=scale)
    assert sprite._rebuild_pixmap() is True

    assert sprite._hit_image is not image, f"{why} 后命中图不得直接别名源帧"
    assert sprite._hit_image.cacheKey() != image.cacheKey(), (
        f"{why} 后命中图与源帧必须不同缓冲（否则变换会污染源帧）")
    assert sprite._hit_image.format() == QImage.Format.Format_ARGB32_Premultiplied


def test_transform_then_source_change_does_not_leak(monkeypatch):
    """变换模式下的命中图与源帧解耦：换帧后旧命中图内容不变（无别名污染）。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    first = _patterned_image()
    sprite, clip = _sprite(first, facing="right", scale=0.5)
    sprite._rebuild_pixmap()
    old_hit = sprite._hit_image
    old_key = old_hit.cacheKey()
    old_alpha = (old_hit.pixel(0, 0) >> 24) & 0xFF

    second = _patterned_image()
    second.fill(0)
    clip.image = second
    clip.frame = 1
    sprite._rebuild_pixmap()

    assert old_hit.cacheKey() == old_key, "旧命中图缓冲被改写了"
    assert (old_hit.pixel(0, 0) >> 24) & 0xFF == old_alpha
    assert sprite._hit_image is not old_hit
