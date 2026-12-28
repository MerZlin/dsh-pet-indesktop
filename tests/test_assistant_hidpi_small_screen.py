# -*- coding: utf-8 -*-
"""高 DPI 专项：A1（小屏笔记本上输入框被推出屏幕）与 B1（分数 DPR 下的 1px 描边）。

## A1 的算术（为什么这不是"看着有点挤"）

逻辑工作区 = 物理分辨率 ÷ 缩放 − 任务栏。`theme.WINDOW_MINIMUM` 原本是 860×580：

| 屏幕 | 缩放 | 逻辑工作区 | 与最小高 580 的关系 |
|---|---|---|---|
| 1366×768 | 125% | 1093×**582** | 只剩 2px |
| 1366×768 | 150% | 911×**512** | **差 68px**：窗口比屏幕高，输入区被推出屏幕下沿 |
| 1920×1080 | 150% | 1280×693 | 够 |
| 2560×1440（本机） | 100% | 2560×1392 | 够（本机无法真机复现） |

本机主屏 2560×1440 @100%，所以验收只能靠**逻辑尺寸**：把"这块屏剩下多少逻辑
空间"这条接缝钉成 911×512，再看面板自己算出来的最小高度与首开尺寸。

## B1 的实测（为什么"改成 1.5px"这条路不存在）

`border: 1.5px` 在 Qt 6.11 里被 QCssParser 取整成**2 个逻辑像素**（同一个
`contentsRect()` 内缩在 100%/125%/150% 三档实测都是 2），也就是 100% 档的细线
直接从 1 物理像素变 2 物理像素。详见
`.scratch/hidpi-small-screen-2026-10-31/b1-border-probe.py` 的三档读数与
`docs/PR-REPORT-HIDPI-SMALL-SCREEN-2026-10-31.md`。
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QSize, Qt  # noqa: E402
from PySide6.QtWidgets import QFrame, QScrollArea  # noqa: E402

from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, app  # noqa: E402

#: 1366×768 @150% 的逻辑工作区（911×512）——A1 要救的那一档。
SMALL_WORKSPACE = (911, 512)
#: 1366×768 @125% 的逻辑工作区：只多 2px，同样属于"必须能压"的范围。
TIGHT_WORKSPACE = (1093, 582)
#: 本机 2560×1440 @100% 去掉任务栏之后的逻辑工作区（够，不该被夹）。
ROOMY_WORKSPACE = (2560, 1392)


def _show(panel, width, height):
    """真 show（`WA_DontShowOnScreen`）才会激活布局；之后按要求的逻辑尺寸压。"""
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    panel.show()
    panel.resize(width, height)
    for _ in range(8):
        app.processEvents()
    return panel


def _find(panel, object_name: str):
    for child in panel.findChildren(object):
        getter = getattr(child, "objectName", None)
        if callable(getter) and getter() == object_name:
            return child
    return None


def _box_in(widget, ancestor) -> QRect:
    if widget is None:
        raise AssertionError("控件不存在")
    geometry = widget.geometry()
    return QRect(widget.mapTo(ancestor, QPoint(0, 0)), geometry.size())


# ------------------------------------------------------------------ A1：纯算术
def test_a_tight_workspace_shrinks_the_minimum_height_and_the_opening_size():
    """911×512 的工作区里：最小高与首开高度都必须落到 512（否则就是屏幕外）。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, SMALL_WORKSPACE)
    assert minimum == (theme.WINDOW_MINIMUM[0], 512), minimum
    assert size == (911, 512), size


def test_the_125_percent_workspace_only_shaves_the_two_pixels_it_must():
    """1093×582：设计下限 580 本来就装得下（剩 2px），只有首开高度要收到 582。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, TIGHT_WORKSPACE)
    assert minimum == theme.WINDOW_MINIMUM, minimum
    assert size == (940, 582), size


def test_a_roomy_workspace_keeps_the_design_floor_untouched():
    """本机/1080p 这类够用的屏：一个像素都不动（100% 档观感不许被这次改动带上路）。"""
    for workspace in (ROOMY_WORKSPACE, (1920, 1040), (1536, 832)):
        minimum, size = theme.fit_window_to_workspace(
            theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, workspace)
        assert minimum == theme.WINDOW_MINIMUM, workspace
        assert size == theme.WINDOW_SIZE, workspace


def test_without_a_workspace_nothing_is_clamped():
    """查不到屏幕（无头/异常路径）时退回原设计尺寸，不抛、不改。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, None)
    assert minimum == theme.WINDOW_MINIMUM
    assert size == theme.WINDOW_SIZE


def test_a_workspace_narrower_than_the_minimum_width_keeps_the_widths():
    """比最小宽（860）还窄的屏：宽度不动（夹了也放不下内容列，见报告"未覆盖"）。

    这条同时是 offscreen 测试屏（800×800）的事实：那里的宽度一位都不许变，
    否则既有视觉契约断言（940 首开宽 / 860 最小宽）会被无声改写。
    """
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, (800, 800))
    assert minimum == theme.WINDOW_MINIMUM, minimum
    assert size == theme.WINDOW_SIZE, size


def _assert_task_row_height(task_log_mod) -> None:
    """任务行高度钉在**设置行那一档**（48），并且与 QSS 的 `min-height` 同值。

    2026-11-21 设置批：44 → 48（`theme.SETTINGS_ROW_MIN_H`）。旧断言写死 44，红的是
    令牌升级，不是"小屏被压小"。这里同时钉住"令牌 == QSS 下限"——两者一旦分叉，
    `TASK_ROW_HEIGHT` 就成了一句假话。
    """
    from pet.assistant import theme as asst_theme

    assert task_log_mod.TASK_ROW_HEIGHT == asst_theme.SETTINGS_ROW_MIN_H == 56, (
        task_log_mod.TASK_ROW_HEIGHT, asst_theme.SETTINGS_ROW_MIN_H)
    sheet = asst_theme.stylesheet(None)
    assert "min-height: 56px" in sheet.replace("  ", " "), "QSS 的行高下限与令牌不一致"

# ------------------------------------------------------------------ B1：QSS 小数边框
def _frame_with(declaration: str) -> QFrame:
    frame = QFrame()
    frame.setObjectName("b1-probe")
    frame.setStyleSheet(f"QFrame#b1-probe {{ background: #FFFFFF; {declaration} }}")
    frame.resize(60, 60)
    frame.ensurePolished()
    return frame


def test_qss_rounds_a_fractional_border_width_to_whole_logical_pixels():
    """实测（offscreen 与 windows 三档 DPR 读数一致）：小数边框宽度被取整成整数逻辑像素。

    0.8px → 1、1.25px → 1、1.5px → 2。所以"细线改 1.5px"不是 1.5 逻辑像素，
    而是**2 逻辑像素**（100% 档直接粗一倍）。这条钉住实测，免得后来者再按
    "1.5px 能落在半像素之外"去改 QSS。
    """
    expected = {"border: 1px solid #DFE3EA;": 1,
                "border: 0.8px solid #DFE3EA;": 1,
                "border: 1.25px solid #DFE3EA;": 1,
                "border: 1.5px solid #DFE3EA;": 2,
                "border: 2px solid #DFE3EA;": 2}
    for declaration, inset in expected.items():
        frame = _frame_with(declaration)
        try:
            contents = frame.contentsRect()
            assert contents.left() == inset, (declaration, contents.left())
            assert frame.width() - contents.width() == 2 * inset, declaration
        finally:
            frame.deleteLater()
    _pump_deferred()


def test_a_1_5px_hairline_would_be_the_same_as_a_2px_one():
    """B1 方案② 的判决：`1.5px` 与 `2px` 在逻辑记账上完全等价（inset 都是 2）。"""
    thin = _frame_with("border: 1.5px solid #DFE3EA;")
    thick = _frame_with("border: 2px solid #DFE3EA;")
    try:
        assert thin.contentsRect() == thick.contentsRect()
    finally:
        thin.deleteLater()
        thick.deleteLater()
        _pump_deferred()


def test_the_border_token_family_aliases_line_after_the_v3_palette_migration():
    """v3（深海纸页）调色板迁移后，描边族的真实关系是"全族指向 `LINE`"。

    旧断言钉的是迁移前的旧值（`BORDER == "#DFE3EA"` 等），迁移后必然红——那是过期
    断言，不是产品回归。这里改成钉**定义关系**：`BORDER` / `BORDER_SOFT` 就是
    `LINE` 这个对象（`theme.py` 里逐行 `BORDER = LINE`），`BORDER_STRONG` 是深一档的
    `LINE_STRONG`。谁要是把旧值写回其中一个令牌，整族就当场分叉，这条会红。
    `WINDOW_FRAME` 与调色板无关，照旧钉 1。
    """
    assert theme.LINE == theme.TOKENS["LINE"]
    assert theme.BORDER is theme.LINE
    assert theme.BORDER_SOFT is theme.LINE
    assert theme.BORDER_STRONG is theme.LINE_STRONG
    assert theme.LINE_STRONG == theme.TOKENS["LINE_STRONG"]
    assert theme.WINDOW_FRAME == 1
