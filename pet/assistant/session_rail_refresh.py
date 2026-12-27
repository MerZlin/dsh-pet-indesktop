# -*- coding: utf-8 -*-
"""侧栏会话列表的独立异步刷新与按票据发布。

终态路径不再在 GUI 线程用嵌套等待做 `session.list`：读取交给 `OffThreadCall`，
结果按代次 + 面板/上下文 owner 票据发布；旧终态/已切换会话的迟到结果直接丢弃。
"""
from __future__ import annotations

import logging
import weakref

from . import delivery_context
from . import harness_sessions as sessions_mod
from . import session as session_view
from . import session_navigation

log = logging.getLogger(__name__)


def _state(panel):
    state = getattr(panel, "_rail_refresh_state", None)
    if state is None:
        state = {"serial": 0, "ticket": None, "call": None, "online": []}
        panel._rail_refresh_state = state
    return state


def invalidate(panel) -> None:
    state = _state(panel)
    state["serial"] = int(state.get("serial", 0)) + 1
    state["ticket"] = None
    call = state.get("call")
    if call is not None:
        try:
            call.cancel()
        except RuntimeError:
            state["call"] = None


def refresh_for_busy(panel, *, async_online: bool = False) -> None:
    if async_online:
        refresh_async(panel)
    else:
        panel.refresh_sessions()


def refresh_after_terminal(panel, lane, owner_ticket=None) -> None:
    if not delivery_context.panel_alive(panel):
        return
    if lane is not None and getattr(lane, "_closed", False):
        return
    owner = owner_ticket if owner_ticket is not None else delivery_context.capture_owner(panel, lane)
    if lane is not None and not delivery_context.owner_matches(owner, panel, lane):
        return
    refresh_async(panel, expected=owner, lane=lane)


def refresh_async(panel, *, expected=None, lane=None) -> None:
    if not delivery_context.panel_alive(panel):
        return
    current = getattr(panel, "_harness_lane", None)
    if current is None:
        current = lane
    if current is None or getattr(current, "_closed", False):
        panel.refresh_sessions()
        return
    lane = current
    state = _state(panel)
    state["serial"] = int(state.get("serial", 0)) + 1
    serial = state["serial"]
    owner = expected if expected is not None else delivery_context.capture_owner(panel, lane)
    ticket = {"serial": serial, "owner": owner, "lane": weakref.ref(lane)}
    state["ticket"] = ticket
    close_rename = getattr(panel, "_close_session_rename", None)
    if callable(close_rename):
        try:
            close_rename()
        except RuntimeError:
            return
    local = list(session_view.list_meta(panel.config))
    online_cached = list(state.get("online") or ())
    panel._session_metas = local + online_cached
    panel._rebuild_session_rows()
    session_navigation.maybe_restore_recent(panel)

    try:
        assistant = lane.assistant()
        if assistant is None and lane._connection_pending():
            lane._refresh_rail_on_connection = True
        config = panel.config
        available = bool(assistant is not None and assistant.available())
    except Exception:  # noqa: BLE001 - 发现失败退回缓存
        log.warning("Harness 会话发现准备失败（退回本地索引）", exc_info=True)
        assistant, config, available = None, panel.config, False

    if not available:
        def publish_sync():
            try:
                online = list(sessions_mod.discover(config, assistant))
            except Exception:  # noqa: BLE001
                log.warning("Harness 会话发现失败（退回本地索引）", exc_info=True)
                online = []
            _publish(panel, ticket, online)
        publish_sync()
        return

    call = state.get("call")
    if call is None:
        from .offthread import OffThreadCall

        call = OffThreadCall(panel)
        call.settled.connect(lambda result, error, _tok: _on_settled(panel, result, error))
        state["call"] = call
    call.start(lambda: sessions_mod.discover(config, assistant))


def _on_settled(panel, result, error) -> None:
    if not delivery_context.panel_alive(panel):
        return
    state = _state(panel)
    ticket = state.get("ticket")
    if not ticket or ticket.get("serial") != state.get("serial"):
        return
    if error:
        log.warning("Harness 会话发现失败（退回缓存）：%s", error)
        try:
            online = list(sessions_mod.list_sessions(panel.config))
        except Exception:  # noqa: BLE001
            online = []
    else:
        online = list(result or ())
    _publish(panel, ticket, online)


def _publish(panel, ticket, online) -> None:
    if not delivery_context.panel_alive(panel):
        return
    state = _state(panel)
    if ticket.get("serial") != state.get("serial") or state.get("ticket") is not ticket:
        return
    lane_ref = ticket.get("lane")
    lane = lane_ref() if lane_ref is not None else None
    if lane is None:
        lane = getattr(panel, "_harness_lane", None)
    if not delivery_context.owner_matches(ticket.get("owner"), panel, lane):
        state["ticket"] = None
        return
    state["ticket"] = None
    state["online"] = list(online)
    local = list(session_view.list_meta(panel.config))
    panel._session_metas = local + list(online)
    panel._rebuild_session_rows()
    session_navigation.maybe_restore_recent(panel)


__all__ = [
    "invalidate",
    "refresh_after_terminal",
    "refresh_async",
    "refresh_for_busy",
]
