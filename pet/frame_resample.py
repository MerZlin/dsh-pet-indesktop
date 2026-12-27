# -*- coding: utf-8 -*-
"""帧重采样：一次平滑变换采样（CPU 第二刀，2026-10-31）。

## 为什么单独一个模块

1. **它是一个有名字的性能决定，不该埋在 sprite 的绘制细节里**：这里的实现
   选择直接决定待机 CPU，改坏它不会有任何功能测试变红，所以它有自己的
   ``tests/test_sprite_frame_compose.py``。
2. **静态守卫的边界**：``tests/test_perf_stats.py::
   test_decode_side_never_writes_images_in_place`` 会扫
   ``pet/pet_sprite.py`` 等五个文件的源码，出现 ``fill()`` 即判失败——那条
   守卫守的是"**帧管线不许往共享帧缓冲里原地写**"。本模块确实要对目标图
   ``fill(0)``，但目标是**本次调用新分配**、调用方拿不到的缓冲，源帧只被读。
   把这段挪到这里，既让那条静态守卫保持原样（它扫的文件一个 `fill()` 都没有），
   又把真正的契约换成**行为断言**（``test_sprite_frame_compose.py::
   test_source_frame_is_never_written_in_place``：重建前后的源帧像素与
   ``cacheKey()`` 逐位不变），而不是靠文件名白名单。

## 为什么不是 ``QImage.scaled(SmoothTransformation)``

Qt 的 ``scaled(Smooth)`` 是可分离高质量滤波器，实测单次（640×360 → 461×259）
烧 **745–1210 µs 进程 CPU**，而调用线程只留 18–65 µs——Qt 6 用线程池并行做，
于是"GUI 线程打点/墙钟"口径严重低估它的代价（旧口径把 ``_rebuild_pixmap``
记成 0.98 ms/帧，实际进程 CPU 约 25% 在这里）。``QPainter`` 的平滑变换采样
是**一次双线性扫描**，同轮配对实测（待机动画钉死、12s × 4 轮）进程 CPU 中位
**−1.4 个百分点（−10.9%）**。

## 代价（如实写在这里，不藏在报告里）

像素从"可分离滤波"变成"双线性"：12 帧逐像素对比（真素材、生产 0.72 缩放）——
**可见像素上平均差 2.28/255，单通道差 >8 的占 6.1%，最大 41/255**，且全部落在
抗锯齿边缘；6× 放大目视对照见
``.scratch/cpu-decode-2-2026-10-31/pixdiff/compare-head-6x.png``（左=旧，中=新，
右=FastTransformation——右图那种硬锯齿就是**没有**采用 Fast 的原因）。

## 目标图为什么要先清零

整幅映射会覆盖每个目标像素，但**源为全透明处**默认合成模式（SourceOver）是
"保留目标"语义，不清零就会漏出新分配缓冲里的垃圾像素（表现为随机彩边）。
``CompositionMode_Source`` 可以免清零，但实测慢 58%（683 vs 432 µs/帧），
所以保留 ``fill(0)``。
"""
from __future__ import annotations

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter

_PREMULTIPLIED = QImage.Format.Format_ARGB32_Premultiplied


def resample_frame(img: QImage, width: int, height: int) -> QImage:
    """把一帧**一次平滑变换采样**到目标物理尺寸，返回新的预乘 QImage。

    输入必须是 ``ARGB32_Premultiplied``（调用方 ``PetSprite._rebuild_pixmap``
    在镜像之后保证）：预乘源 + 预乘目标是 Qt 平滑变换最快的组合，也避免直通
    alpha 缩放产生暗边。**只读** ``img``：不写它的任何字节（行为断言见
    ``tests/test_sprite_frame_compose.py``）。
    """
    target = QImage(width, height, _PREMULTIPLIED)
    target.fill(0)
    painter = QPainter(target)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawImage(QRect(0, 0, width, height), img)
    painter.end()
    return target
