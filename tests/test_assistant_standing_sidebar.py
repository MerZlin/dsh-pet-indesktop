# -*- coding: utf-8 -*-
"""64px 品牌栏与按需会话库的导航、几何和既有会话行为。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QPushButton  # noqa: E402

from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _send, app  # noqa: E402


def _showing(panel, width: int, height: int):
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel


def _top_in_rail(panel, widget) -> int:
    """控件顶端在侧栏坐标系里的 y（几何断言走 Qt 自己的映射，不读布局内部状态）。"""
    return widget.mapTo(panel.sidebar, QPoint(0, 0)).y()


def _composer_top_in_page(panel) -> int:
    return panel.composer.mapTo(panel.conversation_page, QPoint(0, 0)).y()


def _blocks(sheet: str) -> list[tuple[str, dict[str, str]]]:
    """(选择器, {属性: 值})：QSS 没有嵌套块，按 `}` 逐条切即可。"""
    import re

    cleaned = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
    out: list[tuple[str, dict[str, str]]] = []
    for chunk in cleaned.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls: dict[str, str] = {}
        for part in body.split(";"):
            if ":" not in part:
                continue
            prop, _, value = part.partition(":")
            decls[prop.strip().lower()] = value.strip()
        out.append((" ".join(selector.split()), decls))
    return out


# ============================================================ 七、ops5.5 复审尾巴
def _pixel_diff(first, second) -> int:
    """两张抓图之间**不同的像素个数**（同一控件、同一尺寸；只比画面）。"""
    a, b = first.toImage(), second.toImage()
    if (a.width(), a.height()) != (b.width(), b.height()):
        return max(a.width() * a.height(), b.width() * b.height())
    return sum(
        1
        for y in range(a.height())
        for x in range(a.width())
        if a.pixel(x, y) != b.pixel(x, y)
    )


def _near(hex_color: str, pixel: str, tolerance: int = 10) -> bool:
    """`pixel`（`#RRGGBB`）在 `hex_color` 的容差内（描边有抗锯齿，不要求逐位相等）。"""
    return all(
        abs(int(hex_color[index:index + 2], 16) - int(pixel[index:index + 2], 16))
        <= tolerance
        for index in (1, 3, 5)
    )
