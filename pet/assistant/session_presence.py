# -*- coding: utf-8 -*-
"""面板侧栏“当前可见会话”与本地/线上来源判定（不依赖 Qt）。"""
from __future__ import annotations


def visible_row_id(panel) -> str:
    """侧栏当前可见行：显式打开的线上会话优先，否则是本地面板会话。"""
    lane = getattr(panel, "_harness_lane", None)
    getter = getattr(lane, "visible_row_id", None)
    if callable(getter):
        try:
            visible = str(getter() or "")
        except Exception:  # noqa: BLE001 - 读不到可见行就退回本地会话
            visible = ""
        if visible:
            return visible
    return panel._current_session_id()


def visible_online_meta(panel):
    """可见行是线上会话时返回它的列表元信息；本地会话返回 None。"""
    visible = visible_row_id(panel)
    if not visible or visible == panel._current_session_id():
        return None
    return next((meta for meta in panel._session_metas
                 if meta.session_id == visible), None)


def leave_online_view(panel) -> None:
    """选回本地会话/新建：结束线上会话借用。"""
    lane = getattr(panel, "_harness_lane", None)
    leave = getattr(lane, "leave_online_view", None)
    if callable(leave):
        leave()


def borrowed_source_mismatch(panel) -> bool:
    """当前可见线上会话是否借用了另一条本地会话（与面板本地 P 不同源）。"""
    lane = getattr(panel, "_harness_lane", None)
    check = getattr(lane, "local_source_mismatch", None)
    return bool(check()) if callable(check) else False


def restore_row_selection(panel) -> bool:
    """把侧栏当前行拉回 visible_row_id；阻断信号避免递归触发切换。"""
    row_of = getattr(panel, "_row_of_session", None)
    widget = getattr(panel, "session_list", None)
    visible = visible_row_id(panel)
    if not callable(row_of) or widget is None or not visible:
        return False
    row = row_of(visible)
    if row < 0:
        return False
    previous = widget.blockSignals(True)
    try:
        widget.setCurrentRow(row)
    finally:
        widget.blockSignals(previous)
    return True


__all__ = ["borrowed_source_mismatch", "leave_online_view", "restore_row_selection",
           "visible_online_meta", "visible_row_id"]
