# -*- coding: utf-8 -*-
"""会话导航：历史打开票据（验权、慢读、页面替换、拒绝/异常上报）与新开面板的最近会话恢复。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from . import delivery_context
from . import session_presence


@dataclass
class NavigationTicket:
    serial: int
    session_id: str
    message_id: str
    context: delivery_context.PanelTicket
    draft_handed: bool = False


def begin(lane, panel, session_id, *, message_id: str = "") -> NavigationTicket:
    lane._navigation_serial = int(getattr(lane, "_navigation_serial", 0)) + 1
    return NavigationTicket(
        serial=lane._navigation_serial,
        session_id=str(session_id or ""),
        message_id=str(message_id or ""),
        context=delivery_context.capture_panel(panel, lane),
    )


def invalidate(lane) -> None:
    lane._navigation_serial = int(getattr(lane, "_navigation_serial", 0)) + 1


@contextmanager
def navigating(lane):
    """一次会话导航正在进行（含嵌套 GUI 事件循环等待）；旧回合卡片动作不得借空窗提交。"""
    lane._navigation_depth = int(getattr(lane, "_navigation_depth", 0)) + 1
    try:
        yield
    finally:
        lane._navigation_depth = max(0, int(getattr(lane, "_navigation_depth", 1)) - 1)


def in_flight(lane) -> bool:
    return int(getattr(lane, "_navigation_depth", 0)) > 0


def still_valid(ticket: NavigationTicket | None, lane, panel, *,
                include_editor: bool = True, include_activity: bool = True) -> bool:
    if ticket is None:
        return False
    return (ticket.serial == int(getattr(lane, "_navigation_serial", -1))
            and delivery_context.panel_matches(
                ticket.context, panel, lane, include_editor=include_editor,
                include_activity=include_activity))


def editor_changed(ticket: NavigationTicket | None, panel) -> bool:
    if ticket is None:
        return True
    return not delivery_context.editor_matches(ticket.context, panel)


def hand_over_draft(ticket: NavigationTicket | None, panel) -> bool:
    """切走前确认最新草稿已经安全交接；失败则取消导航。"""
    if ticket is None:
        return False
    if ticket.draft_handed:
        return True
    try:
        text = str(panel.input_text() or "")
        paths = tuple(panel.attachment_paths or ())
    except Exception:  # noqa: BLE001 - 读不到输入区按没有内容处理
        text, paths = "", ()
    if text or paths:
        stash = getattr(panel, "_stash_draft", None)
        if callable(stash):
            try:
                if stash() is False:
                    return False
            except Exception:  # noqa: BLE001 - 存草稿失败就是没有安全交接
                return False
    ticket.draft_handed = True
    return True


def abort_preserving_draft(ticket: NavigationTicket | None, lane, panel) -> None:
    """导航被拒/失效时，若仍是同一上下文，把等待期间的新编辑存入当前会话草稿。"""
    if ticket is None:
        return
    if not delivery_context.owner_matches(ticket.context, panel, lane):
        return
    if not editor_changed(ticket, panel):
        return
    try:
        has_content = bool(str(panel.input_text() or "").strip()
                           or tuple(panel.attachment_paths or ()))
    except Exception:  # noqa: BLE001
        has_content = False
    if not has_content:
        return
    stash = getattr(panel, "_stash_draft", None)
    if callable(stash):
        try:
            stash()
        except Exception:  # noqa: BLE001 - 草稿旁路失败不改变"这次不切走"
            pass


def _auto_restore_state(panel) -> dict:
    state = getattr(panel, "_session_auto_restore", None)
    if state is None:
        state = {"blocked": False, "restoring": False}
        panel._session_auto_restore = state
    return state


def note_explicit_new(panel) -> None:
    """用户显式开始新对话：之后的侧栏刷新不得再替他切走。"""
    _auto_restore_state(panel)["blocked"] = True


def _is_placeholder(panel) -> bool:
    session = getattr(panel, "session", None)
    current = str(panel._current_session_id() or "")
    if not current or getattr(panel, "_unwritten_id", None) != current:
        return False
    if getattr(session, "messages", None):
        return False
    if session_presence.visible_row_id(panel) != current:
        return False
    lane = getattr(panel, "_harness_lane", None)
    if lane is not None and getattr(lane, "session_id", ""):
        if getattr(lane, "_bound_panel_session_id", None) == current:
            return False
    return True


def _has_user_identity(panel) -> bool:
    try:
        if str(panel.input_text() or "") or tuple(panel.attachment_paths or ()):
            return True
    except Exception:  # noqa: BLE001 - 读不到输入区按有草稿保守处理
        return True
    queue = getattr(panel, "_turn_queue", None)
    if queue is not None:
        try:
            if queue.count():
                return True
        except Exception:  # noqa: BLE001 - 读不到队列按有待办保守处理
            return True
    if getattr(panel, "_pending_submissions", None):
        return True
    if getattr(panel, "_unwritten_turn_messages", None):
        return True
    has_live_work = getattr(panel, "has_live_work", None)
    return bool(has_live_work()) if callable(has_live_work) else False


def _updated_stamp(meta) -> tuple:
    raw = str(getattr(meta, "updated_at", "") or "")
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return (0.0, raw)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    try:
        return (stamp.timestamp(), raw)
    except (ValueError, OSError):
        return (0.0, raw)


def recent_session_id(panel) -> str:
    """侧栏里最近更新的一条会话（不含当前本地会话）。"""
    current = str(panel._current_session_id() or "")
    metas = [meta for meta in (getattr(panel, "_session_metas", ()) or ())
             if str(getattr(meta, "session_id", "") or "")
             and str(meta.session_id) != current]
    if not metas:
        return ""
    best = metas[0]
    best_stamp = _updated_stamp(best)
    for meta in metas[1:]:
        stamp = _updated_stamp(meta)
        if stamp > best_stamp:
            best, best_stamp = meta, stamp
    return str(best.session_id)


def maybe_restore_recent(panel) -> bool:
    """新开面板没有明确活动会话时，自动选中最近会话并恢复正文。

    用已有的 `select_session` 走同一条选择/验权/读回/草稿交接规则。显式新对话、
    输入区草稿、排队/待处理提交或已绑定的会话身份都保留原状。
    """
    if not delivery_context.panel_alive(panel):
        return False
    if int(getattr(panel, "_composer_epoch", 0)) <= 0:
        return False
    state = _auto_restore_state(panel)
    if state["blocked"] or state["restoring"]:
        return False
    lane = getattr(panel, "_harness_lane", None)
    if lane is not None and in_flight(lane):
        return False
    if not (_is_placeholder(panel) and not _has_user_identity(panel)):
        return False
    target = recent_session_id(panel)
    if not target:
        return False
    state["restoring"] = True
    try:
        opened = panel.select_session(target) is True
    finally:
        state["restoring"] = False
    if opened:
        state["blocked"] = True
    return opened


__all__ = [
    "NavigationTicket",
    "abort_preserving_draft",
    "begin",
    "editor_changed",
    "hand_over_draft",
    "in_flight",
    "invalidate",
    "maybe_restore_recent",
    "navigating",
    "note_explicit_new",
    "recent_session_id",
    "still_valid",
]
