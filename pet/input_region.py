# -*- coding: utf-8 -*-
"""「窗口形状 → X11 输入区域」的纯函数层（4.5 A1，PR #383）。

**它解决的是什么**：X11/XWayland 上窗口的输入命中测试由 **XFixes 输入形状**在
X 服务器里做——区域外的点击直接落到下层应用。此前 Linux 侧只有
``platform_passthrough.QtPerPixelInputController`` 的**整窗开关**：它靠 10ms 轮询
按光标位置把整个窗口设成"穿透/不穿透"。两种失败形态都来自那一步：

- 轮询有窗口期：光标刚移进桌宠、下一拍还没落，这一下点击被整窗状态吞掉（或漏过去）；
- 粒度是"整个窗口"：全屏 overlay 的透明区域与身体只能选一个。

XFixes 区域把这两件事一起解决：不透明像素进区域、其余不进，由 X 服务器原子命中。

**分层**：本模块零 Qt、零 ctypes、零 IO——只有几何与一份阈值。所以就连本机
（Windows，无 X11 会话）也能把判据穷举完。真正写 X 服务器的那一层在
``pet/platform_x11_input.py``。

**阈值只有一处**：:data:`ALPHA_HIT_THRESHOLD` 是唯一来源，``overlay_window`` 与
legacy ``window.py`` 都读它。两套阈值会让"Linux 上点得到/点不到"与"Windows 命中
判定"在同一条边缘像素上分叉，那种偏差用户看得见（"这只脚明明画出来了却点不到"）。

**区域表示**：``(x, y, w, h)`` 整数四元组序列，窗口局部坐标、像素单位，允许互相
重叠（XFixes 建区域时按并集处理）。纵向相邻的同宽同 x 行会合并成一个矩形——
一只 200×200 的宠通常只剩个位数矩形，X 请求体积与刷新成本都跟着降。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

#: 命中阈值：``alpha >= 16`` 视为不透明（可点），``< 16`` 视为透明（穿透）。
#: 这个数值是既有的、被两套实现共用的口径（``overlay_window.sprite_at`` 与
#: legacy ``window.py._is_transparent_at``）；本模块只是把它**收成一处**。
#: 为什么是 16：完全透明帧的 alpha 抖动与 JPEG/APNG 解码误差都在 1..15 之间，
#: 16 是"肉眼看不出但确实有像素"的下界，比它小的边缘像素不值得拦点击。
ALPHA_HIT_THRESHOLD = 16

#: 区域矩形的类型别名：``(x, y, width, height)``，窗口局部像素坐标。
Rect = tuple[int, int, int, int]

#: 精灵形状的默认采样步长（像素）。见 :func:`sprite_shape` 的取舍说明。
DEFAULT_STRIDE = 4


@dataclass(frozen=True)
class Shape:
    """一块矩形的 alpha 形状：宽高 + 每像素一个字节的 alpha。

    之所以不直接用 QImage：这一层要能在没有 Qt 的进程里跑（X11 后端、单测、
    将来别的平台）。取一个像素的 alpha 是这个类唯一的行为。

    自检放在构造期：``alpha`` 与宽高对不上时**报错**而不是按 0 读——"形状读起来
    是空的"会让一整只宠物变成不可点，那是最难查的一类故障。
    """

    width: int
    height: int
    alpha: bytes

    def __post_init__(self) -> None:
        if self.width < 0 or self.height < 0:
            raise ValueError(f"形状宽高不许为负：{self.width}x{self.height}")
        expected = self.width * self.height
        if len(self.alpha) != expected:
            raise ValueError(
                f"形状 alpha 字节数 {len(self.alpha)} 与 {self.width}x{self.height}"
                f"={expected} 不一致")

    def alpha_at(self, x: int, y: int) -> int:
        """取 (x, y) 的 alpha；越界按 0（全透明）——区域外本来就不该可点。"""
        if x < 0 or y < 0 or x >= self.width or y >= self.height:
            return 0
        return self.alpha[y * self.width + x]


def shape_is_transparent(shape: Shape, x: int, y: int,
                         *, threshold: int = ALPHA_HIT_THRESHOLD) -> bool:
    """(x, y) 是否透明（= 该点该穿透）。

    与 legacy 判据逐字同义：``alpha < 阈值`` 即透明。
    """
    return shape.alpha_at(x, y) < threshold


def _row_runs(shape: Shape, y: int, threshold: int) -> list[tuple[int, int]]:
    """单行的不透明连续段：``[(x, width), ...]``，左到右。"""
    runs: list[tuple[int, int]] = []
    start = -1
    for x in range(shape.width):
        opaque = shape.alpha_at(x, y) >= threshold
        if opaque and start < 0:
            start = x
        elif not opaque and start >= 0:
            runs.append((start, x - start))
            start = -1
    if start >= 0:
        runs.append((start, shape.width - start))
    return runs


def input_region(shape: Shape, *,
                 threshold: int = ALPHA_HIT_THRESHOLD) -> tuple[Rect, ...]:
    """形状 → 输入区域矩形序列（**这就是"不透明区域可点"的判据**）。

    做法：逐行取不透明连续段，纵向把 ``(x, width)`` 完全相同的段合并。合并只是
    减少矩形数量，语义仍是"区域 = 不透明像素的并集"。
    """
    if shape.width <= 0 or shape.height <= 0:
        return ()

    rects: list[list[int]] = []
    #: 上一行仍在长高的段：``(x, w) -> rects 下标``。
    live: dict[tuple[int, int], int] = {}
    for y in range(shape.height):
        runs = _row_runs(shape, y, threshold)
        next_live: dict[tuple[int, int], int] = {}
        for key in runs:
            index = live.get(key)
            if index is None:
                rects.append([key[0], y, key[1], 1])
                next_live[key] = len(rects) - 1
            else:
                rects[index][3] += 1
                next_live[key] = index
        live = next_live
    return tuple((r[0], r[1], r[2], r[3]) for r in rects)


def region_contains(region: Iterable[Rect], x: int, y: int) -> bool:
    """(x, y) 是否落在区域里（任一矩形命中即真）。"""
    for rx, ry, rw, rh in region:
        if rx <= x < rx + rw and ry <= y < ry + rh:
            return True
    return False


def compose_input_region(*, mouse_through: bool, press_active: bool, visible: bool,
                         width: int, height: int,
                         shape_region: Sequence[Rect]) -> tuple[Rect, ...]:
    """把"该不该穿透"的三条强制分支折进区域（与 ``passthrough_decision`` 同序）。

    分支顺序**必须**与 ``per_pixel_input.passthrough_decision`` 逐条对应，
    否则两条路径会在同一个像素上给出相反答案（一处穿透、一处不穿透）：

    1. ``mouse_through``（用户手动穿透开关）→ 区域恒空（整窗穿透）；
    2. 拖拽中或窗口不可见 → 整窗（拖拽期必须持续收事件；隐藏窗口收不到事件，
       但保持"整窗"语义才能让两条路径逐格相等）；
    3. 其余 → 形状区域本身。
    """
    if mouse_through:
        return ()
    if press_active or not visible:
        if width <= 0 or height <= 0:
            return ()
        return ((0, 0, width, height),)
    return tuple(shape_region)


def sprite_shape(alpha_at: Callable[[int, int], int], *, x: int, y: int,
                 width: int, height: int,
                 stride: int = DEFAULT_STRIDE) -> Shape:
    """把一只精灵的绘制矩形粗采样成 :class:`Shape`。

    **为什么粗采样而不是逐像素**：全屏 overlay 上逐像素建形状是每帧几百万次
    ``alpha_at``，10ms 档根本跑不动。按 ``stride`` 取格点（默认 4px）把成本压到
    ``w*h/16``；代价是区域边界有 ±stride/2 的量化，**偏保守方向**不可知：格点
    不透明则整格可点，所以薄于 stride 的细节可能点不到——这与"整窗开关"相比
    仍然是严格进步（后者在最坏情况下整屏可点或整屏穿透）。

    ``alpha_at`` 收窗口局部坐标；本函数负责把格点换算过去。
    """
    if stride <= 0:
        raise ValueError(f"采样步长必须为正：{stride}")
    if width <= 0 or height <= 0:
        return Shape(width=0, height=0, alpha=b"")

    cols = math.ceil(width / stride)
    rows = math.ceil(height / stride)
    buf = bytearray(cols * rows)
    for row in range(rows):
        for col in range(cols):
            value = int(alpha_at(x + col * stride, y + row * stride))
            buf[row * cols + col] = max(0, min(255, value))
    return Shape(width=cols, height=rows, alpha=bytes(buf))


def scaled_region(region: Iterable[Rect], *, stride: int, dx: int, dy: int) -> tuple[Rect, ...]:
    """格点区域 → 窗口局部像素区域（乘步长、加原点）。"""
    if stride <= 0:
        raise ValueError(f"采样步长必须为正：{stride}")
    return tuple(
        (rx * stride + dx, ry * stride + dy, rw * stride, rh * stride)
        for rx, ry, rw, rh in region
    )
