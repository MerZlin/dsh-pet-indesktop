# -*- coding: utf-8 -*-
"""跨屏尺寸策略（4.5 小项）的设置页表面：二级行、显隐回显、唯一写点。

为什么单独成模块：``pet/modern_settings_dialog.py`` 有单向行数预算
（``tests/test_architecture.py::test_modern_settings_dialog_py_line_budget``），
按 AGENTS「新职责先拆进 settings_domains/」把这块表面搬出来；对话框只留三行钩子
（建行、父开关联动、保存时写回）。

契约（与 ``tests/test_settings_cross_screen_size_mode.py`` 一一对应）：

1. 这一行是「允许桌宠跨屏」的**二级缩进行**（``childSetting`` 属性 + 左缩进 14 px），
   不是同级并列行，也不再放一个同款开关；
2. 父开关关掉 = **整行隐藏**（``hide()``，不是置灰）；打开 = 显示并按配置回显；
3. 关闭再打开记住选择：值只有主配置 ``cross_screen_size_mode`` 一处（菜单不复制）；
4. 保存走 ``write_size_mode``（唯一写点，父开关隐藏时同样原样写回）。
"""
from __future__ import annotations

from .. import settings_pet_controls
from ..config import CROSS_SCREEN_SIZE_MODES
from ..settings_widgets import SettingRow

ROW_KEY = "cross_screen_size_mode"
DEFAULT_MODE = "keep"
#: 二级行左缩进的额外像素（与卡片分隔线内缩同量）
CHILD_INDENT_PX = 14


def install(dialog, rows: list) -> SettingRow | None:
    """建行 → 追加到 ``rows`` → 与父开关联动（对话框只调这一个入口）。"""
    row = build_row(dialog)
    if row is not None:
        rows.append(row)
        wire_parent(dialog)
    return row


def build_row(dialog) -> SettingRow | None:
    """在对话框上建这一行（调用方负责把它塞进「窗口与系统」的 rows 里）。"""
    select = getattr(dialog, "cross_screen_size_mode_select", None)
    if select is None:
        return None
    row = SettingRow(
        ROW_KEY,
        "跨屏后的大小",
        settings_pet_controls.CROSS_SCREEN_SIZE_MODE_HINT,
        select,
    )
    row.setProperty("childSetting", True)
    _indent(row)
    dialog.cross_screen_size_mode_row = row
    return row


def _indent(row: SettingRow) -> None:
    """左缩进一格（复用行自己的边距，不新增 QSS/色值）。"""
    layout = row.layout()
    if layout is None:
        return
    margins = layout.contentsMargins()
    layout.setContentsMargins(
        margins.left() + CHILD_INDENT_PX, margins.top(),
        margins.right(), margins.bottom())


def wire_parent(dialog) -> None:
    """父开关联动：勾选变化即同步显隐；并在建行时先同步一次。"""
    check = getattr(dialog, "cross_screen_check", None)
    if check is None:
        return
    sync_visibility(dialog)
    try:
        check.toggled.connect(lambda _checked=False: sync_visibility(dialog))
    except (AttributeError, RuntimeError):
        return


def sync_visibility(dialog) -> None:
    """父开关关掉 → 整行隐藏；打开 → 显示并按配置回显当前值。"""
    row = getattr(dialog, "cross_screen_size_mode_row", None)
    select = getattr(dialog, "cross_screen_size_mode_select", None)
    if row is None or select is None:
        return
    check = getattr(dialog, "cross_screen_check", None)
    enabled = bool(check.isChecked()) if check is not None else True
    if enabled:
        row.show()
        _echo_value(dialog, select)
    else:
        row.hide()


def _echo_value(dialog, select) -> None:
    config = getattr(dialog, "config", None)
    raw = str((config.get(ROW_KEY, DEFAULT_MODE) if config is not None else DEFAULT_MODE)
              or DEFAULT_MODE).strip().lower()
    if raw not in CROSS_SCREEN_SIZE_MODES:
        raw = DEFAULT_MODE
    index = next((i for i in range(select.count())
                  if str(select.itemData(i)) == raw), 0)
    if select.currentIndex() != index:
        select.setCurrentIndex(index)


def write_size_mode(dialog) -> bool:
    """唯一写点：把选择写进配置（父开关隐藏时也原样写回）。返回是否写入。"""
    select = getattr(dialog, "cross_screen_size_mode_select", None)
    config = getattr(dialog, "config", None)
    if select is None or config is None:
        return False
    value = str(select.currentData() or DEFAULT_MODE).strip().lower()
    if value not in CROSS_SCREEN_SIZE_MODES:
        value = DEFAULT_MODE
    config.set(ROW_KEY, value)
    return True
