# -*- coding: utf-8 -*-
"""Configurable application shortcuts used only by the modern menu."""
from __future__ import annotations

import logging
import os

from PySide6.QtCore import QFileInfo, QRectF, QProcess, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import QFileIconProvider, QMenu

from .. import platform_facts
from ..config import DEFAULT_QUICK_LAUNCH_APPS
from .icons import vector_menu_icon
from .shared import add_submenu, connect_action

log = logging.getLogger(__name__)


def _quick_launch_gated() -> bool:
    """快捷启动模块未激活 → True（右键快捷启动动作的**回调**闸）。

    菜单层已按激活快照投影（``registry.available_ids``，``quick_launch`` 在
    ``features.quick_launch.menu_action_ids`` 里），这里兜底绕过菜单的直达回调：
    旧布局残留、用户编排里的陈旧节点、外部调用都不该在模块停用后还能建子菜单
    或拉起外部程序。``is_active`` 在快照未冻结（测试/工具）时恒真，行为与旧版一致。
    """
    from .. import feature_activation

    if feature_activation.is_active("quick_launch"):
        return False
    log.info("快捷启动模块未激活，忽略右键快捷启动动作")
    return True


def configured_quick_apps(config) -> list[dict]:
    value = config.get("quick_launch_apps", DEFAULT_QUICK_LAUNCH_APPS)
    return [dict(item) for item in value if isinstance(item, dict)]


# 首次 QFileIconProvider 取应用图标可能较慢；按 (kind, path) 缓存结果
_QUICK_ICON_CACHE: dict[tuple[str, str], QIcon] = {}


def quick_app_icon(menu: QMenu, item: dict) -> QIcon:
    kind = str(item.get("kind") or "")
    path = str(item.get("path") or "")
    cache_key = (kind, path)
    cached = _QUICK_ICON_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if kind == "default_browser":
        icon = vector_menu_icon(menu, "web")
    else:
        icon = QFileIconProvider().icon(QFileInfo(path)) if path else QIcon()
        icon = fitted_application_icon(icon, 18, menu) if not icon.isNull() else vector_menu_icon(menu, "application")
    _QUICK_ICON_CACHE[cache_key] = icon
    return icon


def fitted_application_icon(icon: QIcon, size: int, widget) -> QIcon:
    """Crop provider padding and fill the requested logical icon canvas."""
    if icon.isNull():
        return icon
    dpr = max(1.0, widget.devicePixelRatioF())
    source_size = max(32, round(size * dpr * 2))
    source = icon.pixmap(source_size, source_size)
    source.setDevicePixelRatio(1.0)
    bounds = QRegion(source.mask()).boundingRect()
    if bounds.isEmpty():
        return icon
    canvas = QPixmap(max(1, round(size * dpr)), max(1, round(size * dpr)))
    canvas.setDevicePixelRatio(dpr)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawPixmap(
        QRectF(0.5, 0.5, size - 1.0, size - 1.0),
        source,
        QRectF(bounds),
    )
    painter.end()
    return QIcon(canvas)


def launch_quick_app(item: dict) -> bool:
    if _quick_launch_gated():
        return False
    if item.get("kind") == "default_browser":
        return bool(QDesktopServices.openUrl(QUrl("https://www.google.com/")))
    path = os.path.abspath(os.path.expanduser(str(item.get("path") or "")))
    if not path:
        return False
    if platform_facts.is_macos():
        return bool(QProcess.startDetached("open", [path]))
    if platform_facts.is_windows():
        try:
            os.startfile(path)  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    if os.path.isdir(path):
        return bool(QProcess.startDetached("xdg-open", [path]))
    return bool(QProcess.startDetached(path, []))


def add_quick_launch_menu(menu: QMenu, config) -> QMenu | None:
    if _quick_launch_gated():
        # 模块未激活：连子菜单都不建（菜单层已投影过滤，这是绕过菜单直调
        # 建造器的兜底）。返回 None 是菜单装配约定的「什么都没建」形态，
        # 同 music 的建造器。
        return None
    apps = configured_quick_apps(config)
    submenu = add_submenu(menu, "快捷启动", "application")
    if not apps:
        placeholder = submenu.addAction("尚未配置快捷项")
        placeholder.setEnabled(False)
        return submenu
    for item in apps:
        action = submenu.addAction(quick_app_icon(submenu, item), str(item.get("name") or "应用"))
        action.setProperty("closeOnTrigger", True)
        connect_action(action, lambda item=dict(item): launch_quick_app(item))
    return submenu
