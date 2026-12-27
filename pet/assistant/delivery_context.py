# -*- coding: utf-8 -*-
"""面板/接线身份快照：延迟回调落地前核对宿主、上下文、回合与输入区是否还是原样。

纯数据、零 Qt 顶层 import；GUI 有效性只在快照函数内部延迟询问 shiboken。
"""
from __future__ import annotations

from dataclasses import dataclass


def panel_alive(panel) -> bool:
    if panel is None:
        return False
    try:
        import shiboken6
    except Exception:  # noqa: BLE001 - 无 Qt 绑定的轻量宿主按对象存在处理
        return True
    try:
        return bool(shiboken6.isValid(panel))
    except Exception:  # noqa: BLE001 - 判不了就按失效处理（只拒绝，不误触）
        return False


def _lane_context(lane) -> tuple[int, str]:
    if lane is None:
        return (-1, "")
    getter = getattr(lane, "_context_token", None)
    if callable(getter):
        try:
            token = getter()
            return (int(token[0]), str(token[1]))
        except Exception:  # noqa: BLE001 - 读取失败按失配记账
            return (-2, "")
    return (-1, "")


def _lane_closed(lane) -> bool:
    return bool(lane is not None and getattr(lane, "_closed", False))


def _composer_context(panel) -> tuple:
    getter = getattr(panel, "_composer_context", None)
    if callable(getter):
        try:
            return tuple(getter())
        except Exception:  # noqa: BLE001
            return ()
    try:
        hook = getattr(panel, "_composer_owner", None)
        owner = hook() if callable(hook) else None
        return (owner, int(getattr(panel, "_composer_epoch", 0)))
    except Exception:  # noqa: BLE001
        return ()


def _session_id(panel) -> str:
    getter = getattr(panel, "_current_session_id", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _turn_key(lane) -> tuple:
    if lane is None:
        return ()
    turn = getattr(lane, "turn", None)
    if turn is None:
        return ()
    return (id(turn), str(getattr(turn, "harness_turn_id", "") or ""),
            str(getattr(turn, "turn_id", "") or ""))


def _dispatch_key(lane) -> object:
    ticket = getattr(lane, "_active_dispatch", None) if lane is not None else None
    return None if ticket is None else id(ticket)


def _editor(panel) -> tuple:
    if panel is None:
        return (None, None, None)
    try:
        widget = getattr(panel, "input", None)
        document = getattr(widget, "document", None)
        revision = document().revision() if callable(document) else None
    except Exception:  # noqa: BLE001
        revision = None
    try:
        text_getter = getattr(panel, "input_text", None)
        text = str(text_getter() or "") if callable(text_getter) else None
    except Exception:  # noqa: BLE001
        text = None
    try:
        paths = tuple(str(path) for path in (getattr(panel, "attachment_paths", ()) or ()))
    except Exception:  # noqa: BLE001
        paths = ()
    return (revision, text, paths)


@dataclass(frozen=True)
class OwnerTicket:
    panel_ok: bool
    lane_present: bool
    lane_closed: bool
    context_token: tuple
    composer_context: tuple
    local_session: str


@dataclass(frozen=True)
class PanelTicket(OwnerTicket):
    busy: bool
    turn_key: tuple
    dispatch_key: object
    input_revision: object
    input_text: object
    attachments: tuple


def capture_owner(panel, lane) -> OwnerTicket:
    return OwnerTicket(
        panel_ok=panel_alive(panel),
        lane_present=lane is not None,
        lane_closed=_lane_closed(lane),
        context_token=_lane_context(lane),
        composer_context=_composer_context(panel),
        local_session=_session_id(panel),
    )


def capture_panel(panel, lane) -> PanelTicket:
    revision, text, paths = _editor(panel)
    return PanelTicket(
        panel_ok=panel_alive(panel),
        lane_present=lane is not None,
        lane_closed=_lane_closed(lane),
        context_token=_lane_context(lane),
        composer_context=_composer_context(panel),
        local_session=_session_id(panel),
        busy=bool(getattr(panel, "_busy", False)),
        turn_key=_turn_key(lane),
        dispatch_key=_dispatch_key(lane),
        input_revision=revision,
        input_text=text,
        attachments=paths,
    )


def owner_matches(ticket: OwnerTicket | None, panel, lane, *,
                  allow_closed: bool = False) -> bool:
    """快照落地前核对宿主、上下文与输入区归属。

    `allow_closed=True` 只给已经关闭的接线做终态记账：关闭票在关窗后仍必须与「此刻
    仍然关闭」逐值相等（关窗发生在处理中会由 False→True 失配而中止），普通调用仍
    拒绝任何已关闭的票。
    """
    closed = _lane_closed(lane)
    if allow_closed:
        lane_ok = bool(ticket is not None and ticket.lane_closed == closed)
    else:
        lane_ok = bool(ticket is not None and not ticket.lane_closed and not closed)
    return bool(ticket is not None and ticket.panel_ok and panel_alive(panel)
                and ticket.lane_present == (lane is not None)
                and lane_ok
                and ticket.context_token == _lane_context(lane)
                and ticket.composer_context == _composer_context(panel)
                and ticket.local_session == _session_id(panel))


def editor_matches(ticket: PanelTicket | None, panel) -> bool:
    if ticket is None:
        return False
    revision, text, paths = _editor(panel)
    return (revision == ticket.input_revision and text == ticket.input_text
            and paths == ticket.attachments)


def activity_matches(ticket: PanelTicket | None, panel, lane) -> bool:
    if ticket is None:
        return False
    return (bool(getattr(panel, "_busy", False)) == ticket.busy
            and _turn_key(lane) == ticket.turn_key
            and _dispatch_key(lane) == ticket.dispatch_key)


def panel_matches(ticket: PanelTicket | None, panel, lane, *,
                  include_editor: bool = True, include_activity: bool = True) -> bool:
    if not owner_matches(ticket, panel, lane):
        return False
    if include_activity and not activity_matches(ticket, panel, lane):
        return False
    if include_editor and not editor_matches(ticket, panel):
        return False
    return True


__all__ = [
    "OwnerTicket",
    "PanelTicket",
    "activity_matches",
    "capture_owner",
    "capture_panel",
    "editor_matches",
    "owner_matches",
    "panel_alive",
    "panel_matches",
]
