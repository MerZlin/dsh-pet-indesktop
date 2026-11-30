# -*- coding: utf-8 -*-
"""C3E：同帧镜像共享（3 只同素材宠每帧只镜像一次）。

背景（C3 真实事件循环剖析 `c4-real-loop-profile.json`）：主线程 `_mirror_image`
约占 **15.3%** 主线程 CPU——3 只同素材、同帧、同朝向的宠把**同一张源帧**各镜像
一遍。C2 的帧复用层已经把 `(素材, 帧号)` 解码结果做成共享的同一个 QImage
（`frame_cache.ENABLED = True`），所以三只宠拿到的是**同一个** `cacheKey()`；
C3D 又把命中图默认改成零拷贝，镜像结果可以直接被三者共享。

契约（本文件逐条钉住，对应合同 §4 的 7 条）：

1. **核心反例**：两个 sprite（同源帧、同朝向、同 scale/dpr）先后重建，
   `_mirror_image` 只被调用 **1** 次（改前 2 次），两者命中图是**同一张图**；
2. **像素一致**：共享镜像 vs 每 sprite 独立镜像，alpha 网格逐点一致；
3. **换帧失效**：源帧换一张（`cacheKey` 变）后必须重新镜像，不得返回旧图；
4. **copy 模式不共享**：`HIT_IMAGE_TAKE_OWNERSHIP=False` 时每 sprite 仍各镜像一次；
5. **单条上限**：连续 20 张不同源帧后，模块级缓存只保留 1 条；
6. **无新常驻内存**：换帧后旧镜像被释放（weakref 证据）；
7. **计数口径**：`perf_stats.note_mirror()` 只在实际执行镜像时 +1，命中共享不计。

纪律：全部同步直调 `_rebuild_pixmap()`，不启动 QTimer、不 sleep；
素材是测试内 QImage 现场画的带 alpha 图案。
"""
from __future__ import annotations

import gc
import os
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import catalog
from pet import perf_stats
from pet import pet_sprite as sprite_mod
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

SRC_W, SRC_H = catalog.CANVAS_W, catalog.CANVAS_H   # 640 × 360
GRID_X, GRID_Y = 32, 18


class FakeClip(QObject):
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


def _patterned_image(seed: int = 0):
    """左右不对称的 alpha 图案（镜像后必然不同，便于证明真的镜像了）。"""
    img = QImage(SRC_W, SRC_H, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    for y in range(SRC_H):
        for x in range(SRC_W):
            if (x + y + seed) % 89 == 0:
                alpha = 0
            elif x < SRC_W // 2:
                alpha = 255
            elif y < SRC_H // 2:
                alpha = 128
            else:
                alpha = 40 if seed else 0
            img.setPixel(x, y, (alpha << 24) | ((x * 7 + seed) & 0xFF) << 16
                         | ((y * 5) & 0xFF) << 8 | (0x11 + seed) & 0xFF)
    return img


def _sprite(image, *, facing="right", scale=1.0, dpr=1.0):
    """``facing="right"`` 且库未登记 no_mirror → 走镜像路径。"""
    clip = FakeClip(image)
    sprite = PetSprite(FakeLibrary(clip), pos=QPointF(0, 0), scale=scale)
    sprite.facing = facing
    sprite.set_dpr(dpr)
    assert sprite.bind_clip("idle") is True
    sprite._frame_sig = None
    return sprite, clip


def _mirror_oracle(img: QImage) -> QImage:
    """测试侧镜像口径（与产品同一语义：优先 Qt 6.9+ 的 flipped）。"""
    flipped = getattr(img, "flipped", None)
    if callable(flipped):
        return flipped(Qt.Orientation.Horizontal)
    return img.mirrored(True, False)


def _count_mirror_calls(monkeypatch):
    """统计 ``PetSprite._mirror_image`` 的真实调用次数。"""
    calls = {"n": 0}
    real = PetSprite._mirror_image

    def wrapper(self, img):
        calls["n"] += 1
        return real(self, img)

    monkeypatch.setattr(PetSprite, "_mirror_image", wrapper)
    return calls


def _grid_points(sprite):
    rect = sprite.rect()
    w, h = rect.width(), rect.height()
    points = []
    for j in range(GRID_Y):
        y = round(j * (h - 1) / (GRID_Y - 1))
        for i in range(GRID_X):
            points.append(QPoint(round(i * (w - 1) / (GRID_X - 1)), y))
    for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
                 (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)):
        points.append(QPoint(x, y))
    return points


def _alpha_grid(sprite):
    return [sprite.alpha_at(p) for p in _grid_points(sprite)]


def _reset_share(monkeypatch) -> None:
    """把模块级镜像缓存清空（改前没有这个属性，存在性用 hasattr 兜住）。"""
    if hasattr(sprite_mod, "_MIRROR_SHARE"):
        monkeypatch.setattr(sprite_mod, "_MIRROR_SHARE", None)


@pytest.fixture(autouse=True)
def _fresh_share(monkeypatch):
    """每个用例从"镜像缓存为空"开始（缓存是模块级的，会跨用例残留）。"""
    perf_stats.disable()
    perf_stats.reset()
    _reset_share(monkeypatch)
    yield
    perf_stats.disable()
    perf_stats.reset()


def _share_entry():
    """模块级镜像缓存当前条目（约定：``None`` 或 ``(key, mirrored)`` 单条）。"""
    return getattr(sprite_mod, "_MIRROR_SHARE", None)


# ---------------------------------------------------------------- 1. 核心反例
def test_two_sprites_share_one_mirror(monkeypatch):
    """同源帧 + 同朝向：两次重建只镜像 **1** 次，两者命中图是同一张图。"""
    image = _patterned_image()
    calls = _count_mirror_calls(monkeypatch)

    first, _ = _sprite(image)
    second, _ = _sprite(image)
    assert first._rebuild_pixmap() is True
    assert second._rebuild_pixmap() is True

    assert calls["n"] == 1, (
        f"同一源帧只应镜像一次，实际镜像了 {calls['n']} 次")
    assert first._hit_image.cacheKey() == second._hit_image.cacheKey(), (
        "两只宠必须共享同一份镜像结果")
    assert first._hit_image is second._hit_image


def test_three_sprites_share_one_mirror(monkeypatch):
    """三只同素材宠（C3 剖析的场景）：三次重建仍只镜像一次。"""
    image = _patterned_image()
    calls = _count_mirror_calls(monkeypatch)
    sprites = []
    for _ in range(3):
        sprite, _clip = _sprite(image)
        sprite._rebuild_pixmap()
        sprites.append(sprite)

    assert calls["n"] == 1, f"3 只宠只应镜像一次，实际 {calls['n']} 次"
    keys = {s._hit_image.cacheKey() for s in sprites}
    assert len(keys) == 1, f"3 只宠必须共享同一份镜像，实际 {len(keys)} 份"


def test_mirror_counter_counts_only_real_mirrors(monkeypatch):
    """``note_mirror()`` 只在实际镜像时 +1；命中共享不计。"""
    image = _patterned_image()
    perf_stats.enable()
    try:
        first, _ = _sprite(image)
        second, _ = _sprite(image)
        first._rebuild_pixmap()
        second._rebuild_pixmap()
        assert perf_stats.snapshot()["mirror_calls"] == 1, (
            "命中共享不得计入 mirror_calls，"
            f"实际 {perf_stats.snapshot()['mirror_calls']} 次")
    finally:
        perf_stats.disable()


# ---------------------------------------------------------------- 2. 像素一致
@pytest.mark.parametrize(("facing", "scale"), [("right", 1.0), ("right", 0.5)])
def test_shared_mirror_pixels_match_per_sprite_mirror(monkeypatch, facing, scale):
    """共享镜像与每 sprite 独立镜像的 alpha 采样逐点一致（视觉不变）。"""
    image = _patterned_image()

    # 共享（产品默认）
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    _reset_share(monkeypatch)
    shared, _ = _sprite(image, facing=facing, scale=scale)
    shared._rebuild_pixmap()
    shared_grid = _alpha_grid(shared)

    # 每 sprite 各镜像一次（copy 对照模式）
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", False)
    _reset_share(monkeypatch)
    solo, _ = _sprite(image, facing=facing, scale=scale)
    solo._rebuild_pixmap()
    solo_grid = _alpha_grid(solo)

    assert len(shared_grid) == GRID_X * GRID_Y + 8
    assert shared_grid == solo_grid, (
        f"facing={facing} scale={scale} 共享镜像与独立镜像像素不一致")
    levels = set(shared_grid)
    assert 0 in levels and 255 in levels and any(0 < a < 255 for a in levels)


def test_shared_mirror_equals_mirror_oracle(monkeypatch):
    """共享镜像的内容必须等于"把源帧镜像一次"的结果（逐像素）。"""
    image = _patterned_image()
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    sprite, _ = _sprite(image)
    sprite._rebuild_pixmap()

    expected = _mirror_oracle(image)
    hit = sprite._hit_image
    assert (hit.width(), hit.height()) == (expected.width(), expected.height())
    for y in range(0, SRC_H, 37):
        for x in range(0, SRC_W, 41):
            assert hit.pixel(x, y) == expected.pixel(x, y), f"({x},{y}) 像素不一致"


# -------------------------------------------------------------- 3. 换帧失效
def test_new_frame_invalidates_shared_mirror(monkeypatch):
    """源帧换一张后必须重新镜像，不得返回上一帧的镜像。"""
    first = _patterned_image(seed=0)
    second = _patterned_image(seed=7)          # 内容明显不同
    calls = _count_mirror_calls(monkeypatch)

    sprite, clip = _sprite(first)
    sprite._rebuild_pixmap()
    old_mirror = sprite._hit_image
    old_key = old_mirror.cacheKey()
    assert calls["n"] == 1

    clip.image = second
    clip.frame = 1
    sprite._frame_sig = None
    assert sprite._rebuild_pixmap() is True

    assert calls["n"] == 2, "换帧必须重新镜像一次"
    assert sprite._hit_image.cacheKey() != old_key, "不得返回上一帧的镜像"
    expected = _mirror_oracle(second)
    assert sprite._hit_image.pixel(3, 5) == expected.pixel(3, 5), "镜像内容不是新帧"
    assert _share_entry()[0][0] == second.cacheKey(), "缓存条目必须换成新帧的 key"


def test_second_sprite_picks_up_new_frame(monkeypatch):
    """换帧后两只宠仍共享**新**那一帧的镜像（不是各自的旧图）。"""
    first = _patterned_image(seed=0)
    second = _patterned_image(seed=3)
    a, clip_a = _sprite(first)
    b, clip_b = _sprite(first)
    a._rebuild_pixmap()
    b._rebuild_pixmap()

    for sprite, clip in ((a, clip_a), (b, clip_b)):
        clip.image = second
        clip.frame = 1
        sprite._frame_sig = None
    a._rebuild_pixmap()
    b._rebuild_pixmap()

    assert a._hit_image is b._hit_image, "换帧后仍应是同一份共享镜像"
    assert a._hit_image.cacheKey() == b._hit_image.cacheKey()
    expected = _mirror_oracle(second)
    assert a._hit_image.pixel(3, 5) == expected.pixel(3, 5)


# ------------------------------------------------------- 4. copy 模式不共享
def test_copy_mode_mirrors_per_sprite(monkeypatch):
    """``HIT_IMAGE_TAKE_OWNERSHIP=False`` 时每 sprite 各镜像一次、独立拷贝。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", False)
    image = _patterned_image()
    calls = _count_mirror_calls(monkeypatch)

    first, _ = _sprite(image)
    second, _ = _sprite(image)
    first._rebuild_pixmap()
    second._rebuild_pixmap()

    assert calls["n"] == 2, f"copy 模式每 sprite 各镜像一次，实际 {calls['n']} 次"
    assert first._hit_image.cacheKey() != second._hit_image.cacheKey(), (
        "copy 模式下命中图必须是各自独立的缓冲")
    assert _share_entry() is None, "copy 模式不得写共享缓存"


# ---------------------------------------------------------------- 5. 单条上限
def test_single_entry_cache_after_many_frames(monkeypatch):
    """连续 20 张不同源帧：模块级缓存始终只有 **1** 条，且换成最后一张。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    images = [_patterned_image(seed=i) for i in range(20)]
    sprite, clip = _sprite(images[0])

    for i, image in enumerate(images):
        clip.image = image
        clip.frame = i
        sprite._frame_sig = None
        assert sprite._rebuild_pixmap() is True
        entry = _share_entry()
        assert isinstance(entry, tuple) and len(entry) == 2, (
            f"第 {i} 帧后缓存结构异常：{type(entry)}")
        assert entry[0][0] == image.cacheKey(), f"第 {i} 帧后缓存 key 未替换"

    entry = _share_entry()
    assert entry[0] == (images[-1].cacheKey(), SRC_W, SRC_H,
                        images[-1].format()), "缓存 key 必须含 (cacheKey, w, h, format)"


# ------------------------------------------------------------ 6. 无新常驻内存
def test_old_mirror_released_when_frame_changes(monkeypatch):
    """换帧后旧镜像被释放（缓存不累积，weakref 证死）。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    first = _patterned_image(seed=0)
    second = _patterned_image(seed=5)
    sprite, clip = _sprite(first)
    sprite._rebuild_pixmap()

    ref = weakref.ref(sprite._hit_image)
    assert ref() is not None, "前提：旧镜像还活着（sprite 与缓存各持一份）"

    clip.image = second
    clip.frame = 1
    sprite._frame_sig = None
    sprite._rebuild_pixmap()          # sprite._hit_image 与缓存都换成新图
    gc.collect()

    assert ref() is None, "旧镜像仍被持有：共享缓存泄漏了上一帧"


def test_cache_holds_exactly_one_image(monkeypatch):
    """缓存只持有 1 张镜像图（不是列表/字典，不累积历史帧）。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    images = [_patterned_image(seed=i) for i in range(5)]
    sprite, clip = _sprite(images[0])
    for i, image in enumerate(images):
        clip.image = image
        clip.frame = i
        sprite._frame_sig = None
        sprite._rebuild_pixmap()

    entry = _share_entry()
    assert isinstance(entry, tuple) and len(entry) == 2
    key, mirrored = entry
    assert isinstance(key, tuple) and len(key) == 4
    assert isinstance(mirrored, QImage)
    assert mirrored.cacheKey() == sprite._hit_image.cacheKey()


def test_close_releases_shared_mirror(monkeypatch):
    """Astra P2：最后一只 sprite 关闭后，模块级共享镜像不得常驻。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    sprite, clip = _sprite(_patterned_image(seed=11))
    assert sprite._rebuild_pixmap() is True
    assert _share_entry() is not None, "前提：关闭前缓存里有一张镜像"

    sprite.close()

    assert _share_entry() is None, "close 后共享镜像仍被模块级引用持有"


def test_copy_mode_clears_stale_shared_mirror(monkeypatch):
    """切到 copy 模式时清掉上一次 alias 模式留下的共享条目。"""
    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", True)
    sprite, clip = _sprite(_patterned_image(seed=12))
    sprite._rebuild_pixmap()
    assert _share_entry() is not None

    monkeypatch.setattr(sprite_mod, "HIT_IMAGE_TAKE_OWNERSHIP", False)
    clip.frame = 1
    sprite._frame_sig = None
    sprite._rebuild_pixmap()

    assert _share_entry() is None
