# -*- coding: utf-8 -*-
"""帧重采样口径：一帧只做**一次**平滑变换采样（CPU 第二刀，2026-10-31）。

## 为什么有这份测试

`pet/pet_sprite.py::_rebuild_pixmap` 的缩放环节此前调 ``QImage.scaled(...,
SmoothTransformation)``。那是 Qt 的**可分离高质量滤波器**，实测（离屏、
640×360 → 461×259、单次）在本机烧 **745–1210 µs 进程 CPU**，而它只在调用线程
上留下 18–65 µs——因为 Qt 6 把这活派给线程池（``QThreadPool``）并行做。
后果：① 进程 CPU 里约 **25%** 花在这上面；② 任何"GUI 线程打点/墙钟"口径都
看不见它（``cpu-audit-2026-10-30.py`` 的 ``_rebuild_pixmap`` 单帧 0.98ms 就是这么
低估的）。证据目录：``.scratch/cpu-decode-2-2026-10-31/``。

改成一次 ``QPainter`` 平滑变换采样（``SmoothPixmapTransform``）把缩放落到
**一次采样**上，实测同轮配对省 **1.4 个百分点**（进程 CPU，12 秒 × 4 轮、待机
动画钉死）。像素不再是"可分离滤波"结果，而是 Qt 双线性结果——差异见
``.scratch/cpu-decode-2-2026-10-31/pixdiff/``（12 帧逐像素：可见像素上平均差
2.28/255、>8 的占 6.1%，Zoom 6× 目视对照图同目录）。

## 本文件钉住的契约

1. **一次采样**：`_pixmap` 的像素必须等于"把（镜像后的）帧用一次平滑变换画进
   目标图"的结果——这是与旧实现可区分的机器判据（旧实现给出可分离滤波结果）；
2. **目标尺寸/格式/DPR 不变**：物理尺寸 = ``_scaled_size()``，格式恒为
   ``ARGB32_Premultiplied``，pixmap 携带 dpr（HiDPI 语义与 D2 一致）；
3. **镜像仍先做（且仍走 C3E 共享）**：重采样的输入是镜像后的帧——镜像阶段
   不动，``tests/test_mirror_share.py`` 的契约不受影响；
4. **恒等短路不变**：目标尺寸恰等于帧尺寸时一次采样都不做（O1）；
5. **计数口径不变**：真做重采样时 ``perf_stats.note_scale()`` 恰好 +1。

纪律：全 offscreen、同步直调 ``_rebuild_pixmap()``、不赌时序、不 sleep。
"""
from __future__ import annotations

import gc
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap, QPolygon
from PySide6.QtWidgets import QApplication

from pet import catalog
from pet import perf_stats
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

PM = QImage.Format.Format_ARGB32_Premultiplied
SRC_W, SRC_H = catalog.CANVAS_W, catalog.CANVAS_H        # 640 × 360


@pytest.fixture(autouse=True)
def _drop_qt_temporaries():
    """每个用例结束立即回收 Qt 临时对象。

    **为什么要这条**：本文件的用例会同时持有 640×360 帧、461×259 结果与
    QPixmap；pytest 在**渲染失败回溯的局部变量**时若恰好触发一次 GC，
    PySide6 6.11 + Python 3.13 会以 ``Fatal Python error: Aborted``
    直接杀掉进程（RED 阶段实测：默认 ``--tb`` 下 4 条失败后 abort，
    ``--tb=line`` 正常）。把回收钉在每个用例末尾，失败输出才稳定可得。
    """
    yield
    gc.collect()


# ---------------------------------------------------------------- 假件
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

    def currentPixmap(self):
        return QPixmap()

    def start(self):
        """ClipProtocol 核心成员：替身按"接受"返回。"""
        return True

    def stop(self):
        """ClipProtocol 核心成员：替身不需要真正的收口。"""

    def jumpToFrame(self, _index):
        """ClipProtocol 核心成员：替身不做真实跳帧，接受即成功。"""
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class FakeLibrary:
    def __init__(self, clip, character_id="fake_char"):
        self._clip = clip
        self.no_mirror: set[str] = set()
        self.character_id = character_id

    def movie(self, name, **_kw):
        return self._clip


def _detail_frame() -> QImage:
    """带斜边/细线/半透明渐变的图案帧（两种采样器在此必然给出不同像素）。"""
    img = QImage(SRC_W, SRC_H, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    # 斜的彩色楔形：缩放时采样器差异最明显
    painter.setPen(Qt.PenStyle.NoPen)
    for i in range(0, SRC_W, 7):
        painter.setBrush(QColor((i * 37) % 256, (i * 91) % 256, (i * 13) % 256,
                                255 - (i % 40) * 6))
        painter.drawPolygon(QPolygon([
            QPoint(i, 20),
            QPoint(min(SRC_W - 1, 40 + i), 340),
            QPoint(min(SRC_W - 1, 10 + i), 340)]))
    # 细横线 + 半透明渐层
    painter.setBrush(QColor(250, 250, 250, 120))
    painter.drawRect(QRect(0, 150, SRC_W, 3))
    painter.setBrush(QColor(20, 20, 30, 200))
    painter.drawEllipse(QRect(360, 60, 200, 160))
    painter.end()
    return img


def _sprite(image, *, facing="left", scale=0.72, dpr=1.0):
    clip = FakeClip(image)
    sprite = PetSprite(FakeLibrary(clip), pos=QPointF(0, 0), scale=scale)
    sprite.facing = facing
    sprite.set_dpr(dpr)
    assert sprite.bind_clip("idle") is True
    sprite._frame_sig = None
    return sprite, clip


def _mirrored(img: QImage) -> QImage:
    flipped = getattr(img, "flipped", None)
    if callable(flipped):
        return flipped(Qt.Orientation.Horizontal)
    return img.mirrored(True, False)


def _single_pass_oracle(src: QImage, w: int, h: int) -> QImage:
    """测试侧参考实现：一次平滑变换采样（预乘目标、整幅映射）。

    与产品实现**独立书写**（这里直接写 QPainter 调用，不 import 产品函数），
    因此它能区分"产品是否真的一次采样"——这正是旧实现会失败的地方。
    """
    img = src if src.format() == PM else src.convertToFormat(PM)
    dst = QImage(w, h, PM)
    dst.fill(0)
    painter = QPainter(dst)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawImage(QRect(0, 0, w, h), img)
    painter.end()
    return dst


def _separable_oracle(src: QImage, w: int, h: int) -> QImage:
    """旧口径：Qt 可分离高质量滤波器（``scaled(Smooth)``）。"""
    img = src if src.format() == PM else src.convertToFormat(PM)
    return img.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                      Qt.TransformationMode.SmoothTransformation)


def _diff(a: QImage, b: QImage) -> tuple[int, int]:
    """(最大单通道差, 差异像素数(>2))。"""
    assert (a.width(), a.height()) == (b.width(), b.height())
    maxd = 0
    over = 0
    for y in range(a.height()):
        for x in range(a.width()):
            pa, pb = a.pixel(x, y), b.pixel(x, y)
            d = 0
            for shift in (0, 8, 16, 24):
                d = max(d, abs(((pa >> shift) & 0xFF) - ((pb >> shift) & 0xFF)))
            maxd = max(maxd, d)
            if d > 2:
                over += 1
    return maxd, over


# ---------------------------------------------------------------- 1. 一次采样
def test_resample_pixels_equal_single_pass_smooth_transform():
    """重建出的帧必须等于"一次平滑变换采样"的结果（旧实现给的是可分离滤波）。"""
    src = _detail_frame()
    sprite, _clip = _sprite(src)
    assert sprite._rebuild_pixmap() is True

    w, h = sprite._scaled_size()
    got = sprite._pixmap.toImage()
    want = _single_pass_oracle(src, w, h)
    assert (got.width(), got.height()) == (w, h)
    maxd, over = _diff(got, want)
    assert over == 0, (
        f"帧重采样不是一次平滑变换采样（与参考实现最大差 {maxd}/255、"
        f"差异像素 {over} 个）")


def test_the_two_samplers_actually_differ_on_this_frame():
    """护栏：本文件的图案帧上两种采样器必须**给不同像素**。

    否则上一条用例在"两种实现恰好一致"的退化素材上会假绿。
    """
    src = _detail_frame()
    w, h = int(round(SRC_W * 0.72)), int(round(SRC_H * 0.72))
    maxd, over = _diff(_separable_oracle(src, w, h), _single_pass_oracle(src, w, h))
    assert over > 0, "两种采样器在本素材上给出完全相同的像素，这条护栏失效"
    assert maxd > 2, f"两种采样器只差 {maxd}/255，区分度不足"


# ---------------------------------------------------------------- 2. 契约不变
@pytest.mark.parametrize(("scale", "dpr"), [(0.72, 1.0), (0.5, 1.0), (0.72, 1.5)])
def test_compose_keeps_size_format_and_dpr(scale, dpr):
    """物理尺寸 = ``_scaled_size()``、格式恒为预乘、pixmap 携带 dpr。"""
    src = _detail_frame()
    sprite, _clip = _sprite(src, scale=scale, dpr=dpr)
    assert sprite._rebuild_pixmap() is True

    w, h = sprite._scaled_size()
    pixmap = sprite._pixmap
    assert (pixmap.width(), pixmap.height()) == (w, h)
    assert pixmap.devicePixelRatio() == pytest.approx(dpr)
    hit = sprite._hit_image
    assert (hit.width(), hit.height()) == (w, h)
    assert hit.format() == PM
    assert (w, h) == (max(1, round(SRC_W * scale * dpr)),
                      max(1, round(SRC_H * scale * dpr)))


# ---------------------------------------------------------------- 3. 镜像先做
@pytest.mark.parametrize("facing", ["left", "right"])
def test_mirror_is_applied_to_the_source_before_resampling(facing):
    """重采样的输入是（C3E 共享的）镜像帧——镜像阶段语义原样保留。"""
    src = _detail_frame()
    sprite, _clip = _sprite(src, facing=facing)
    assert sprite._rebuild_pixmap() is True

    w, h = sprite._scaled_size()
    expected_src = _mirrored(src) if facing == "right" else src
    want = _single_pass_oracle(expected_src, w, h)
    maxd, over = _diff(sprite._pixmap.toImage(), want)
    assert over == 0, (
        f"facing={facing}：镜像/重采样顺序不对（最大差 {maxd}/255、差异 {over} 像素）")


# ---------------------------------------------------------------- 4. 恒等短路
@pytest.mark.parametrize("premultiplied", [True, False])
def test_identity_size_skips_resampling(premultiplied):
    """目标尺寸恰等于帧尺寸时一次采样都不做（O1 短路保留）。

    两种源格式都覆盖：已是预乘时不 convert、也不重采样（命中图直接持有源帧）；
    非预乘时只 convert 一次、仍然不重采样。
    """
    src = _detail_frame()
    if premultiplied:
        src = src.convertToFormat(PM)
    sprite, _clip = _sprite(src, facing="left", scale=1.0, dpr=1.0)
    assert sprite._scaled_size() == (SRC_W, SRC_H)

    perf_stats.enable()
    try:
        perf_stats.reset()
        assert sprite._rebuild_pixmap() is True
        assert perf_stats.snapshot()["scale_calls"] == 0, "恒等尺寸不得重采样"
    finally:
        perf_stats.disable()
    hit = sprite._hit_image
    assert (hit.width(), hit.height()) == (SRC_W, SRC_H)
    assert hit.format() == PM
    if premultiplied:
        assert hit.cacheKey() == src.cacheKey(), "恒等尺寸下命中图应直接持有源帧"


def test_resample_is_counted_once_per_rebuild():
    """真做重采样时 ``note_scale()`` 恰好 +1（C0 计数口径不变）。"""
    src = _detail_frame()
    sprite, _clip = _sprite(src)
    perf_stats.enable()
    try:
        perf_stats.reset()
        assert sprite._rebuild_pixmap() is True
        assert perf_stats.snapshot()["scale_calls"] == 1
        # 同一帧再次重建：签名快路径，不重复计数
        clip = sprite._clip
        clip.frame = 0
        sprite._frame_sig = None
        assert sprite._rebuild_pixmap() is True
        assert perf_stats.snapshot()["scale_calls"] == 2
    finally:
        perf_stats.disable()


# ------------------------------------------------- 5. 源帧只读（替代静态扫描）
def test_source_frame_is_never_written_in_place():
    """重采样**只读**源帧：重建前后的像素与 ``cacheKey()`` 逐位不变。

    这是 ``tests/test_perf_stats.py::test_decode_side_never_writes_images_in_place``
    （AST 扫 ``fill()``/``bits()``/``setPixel*()`` 的静态守卫）在新重采样路径上
    的**行为等价物**：重采样需要对目标图清零，那个目标图是本次调用新分配的
    局部缓冲（调用方拿不到），源帧一个字节都不许动。AST 守卫扫的是五个既有
    文件的源码，重采样已迁到 ``pet/frame_resample.py``，所以这里用真像素钉住
    它真正想保住的东西——C1 零拷贝所有权契约的前提（解码侧只替换、不原地写）。
    """
    src = _detail_frame().convertToFormat(PM)
    before = {y: [src.pixel(x, y) for x in range(0, SRC_W, 37)]
              for y in range(0, SRC_H, 31)}
    key_before = src.cacheKey()

    sprite, _clip = _sprite(src, facing="right")
    assert sprite._rebuild_pixmap() is True

    assert src.cacheKey() == key_before, "源帧缓冲被换掉了（不许原地改/替换）"
    for y, row in before.items():
        assert [src.pixel(x, y) for x in range(0, SRC_W, 37)] == row, (
            f"源帧第 {y} 行像素被重采样改写了")

