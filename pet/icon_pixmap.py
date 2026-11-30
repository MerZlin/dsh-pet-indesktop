# -*- coding: utf-8 -*-
"""整帧画布 → 图标 pixmap：裁掉透明留白（:func:`cropped_alpha_bounds`）再等比平滑
缩放（:func:`cropped_icon_pixmap`）。

**为什么必须裁**：动画帧是整张视频画布，角色只占中间一块。直接 ``scaled()``
会把角色缩成几个像素——``context_menus/icons.py`` 的
``fitted_pet_pixmap_icon`` 记录了同一个坑。这条"裁 + 等比缩放"原先有两份逐行相同
的实现（``PetWindow._crop_icon_pixmap`` 与 ``overlay_shell._crop_icon_pixmap``，
2026-11-26 结构审计 P1-4），消费方分别是托盘/菜单/聊天头像与托盘/灵动岛头像；
现在只剩这一份，两处调用点只委派。

**裁与缩放拆成两个函数，是因为第三个消费者的后半步不一样**：菜单槽位上的头像与
动画叶片（``fitted_pet_pixmap_icon``）要的是"裁完的像素"，不是 ``scaled()`` 的
结果——它按槽位重画：先 ``setDevicePixelRatio(1.0)`` 抹掉帧上残留的 Retina
元数据（否则 Qt 会把 32px 的源当成 16 逻辑 px，这就是"头像很小"那次的成因），再
在 ``size * dpr`` 的物理画布上以 4% 外扩居中画。所以这里暴露**裁**这一步而不是
复制它；缩放那一半是菜单槽位独有的，留在原处。

**判据是有意保留的旧口径，不要"顺手改好"**（前两条属于 :func:`cropped_alpha_bounds`）：

- 边界取自 ``createAlphaMask()`` 的**默认阈值**：alpha ≥ 128 进 mask、127 不进
  （``tests/test_window_rendering.py`` 钉住了这条）。所以半透明帧按"存在不透明
  像素的最小矩形"裁，不是按 alpha > 0 裁——换成后者会改变半透明角色帧的图标尺寸
  与构图。
- 边界无效（全透明帧、空图）时**不裁**，整张画布原样交给缩放。这不是错误分支：
  空 ``QPixmap`` 于是得到空 ``QPixmap``（``scaled`` 对 null 返回 null，不抛异常），
  全透明帧得到一个等比缩小后的透明 pixmap，而不是空图——调用方正是靠"非 null"
  判断帧已就绪。同一判据对菜单槽位也成立：不裁时它就是把整张画布画进槽位。
- 缩放固定 ``KeepAspectRatio`` + ``SmoothTransformation``：图标槽位只有 16~64 px，
  缩得狠，最近邻会出锯齿。

纯 ``QPixmap`` 进 ``QPixmap`` 出，不碰任何 widget；线程由调用方负责（Qt 规矩：
pixmap 只在 GUI 线程上构造与缩放）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QBitmap, QPixmap, QRegion

__all__ = ["cropped_alpha_bounds", "cropped_icon_pixmap"]


def cropped_alpha_bounds(pm: QPixmap) -> QPixmap:
    """裁到 alpha mask 边界内，不缩放；边界无效时原对象返回。

    DPR 元数据随裁剪结果保留（``QPixmap.fromImage`` 从图像带过来），要不要抹平
    由调用方决定——菜单槽位必须先抹平，托盘图标不需要。
    """
    image = pm.toImage()
    bounds = QRegion(QBitmap.fromImage(image.createAlphaMask())).boundingRect()
    if bounds.isValid() and not bounds.isEmpty():
        return QPixmap.fromImage(image.copy(bounds))
    return pm


def cropped_icon_pixmap(pm: QPixmap, size: int) -> QPixmap:
    """把一帧画布收成 ``size`` 见方的图标（裁透明留白 → 等比平滑缩放）。

    长边贴到 ``size``、短边按比例保留（不填满、不居中，居中由调用方决定）。
    """
    return cropped_alpha_bounds(pm).scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
