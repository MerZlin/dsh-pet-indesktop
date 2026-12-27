# -*- coding: utf-8 -*-
"""一次发送派发的可取消票据：区分未写、已写待 ACK 与已受理/Cancel 中。"""
from __future__ import annotations

PHASE_PREPARING = "preparing"
PHASE_SUBMITTING = "submitting"
PHASE_ACCEPTED = "accepted"
PHASE_CANCELLING = "cancelling"
PHASE_SETTLED = "settled"


class DispatchTicket:
    def __init__(self, turn_id: str, context_origin, *, session_id: str = "") -> None:
        self.turn_id = str(turn_id or "")
        self.context_origin = context_origin
        self.session_id = str(session_id or "")
        self.phase = PHASE_PREPARING
        self.cancel_reason = ""          # "" / "stop" / "close"
        self.turn = None
        self.cancel_token = None
        self.settled = False

    @property
    def cancelled(self) -> bool:
        return bool(self.cancel_reason)

    @property
    def closing(self) -> bool:
        return self.cancel_reason == "close"

    def request_cancel(self, reason: str) -> str:
        reason = "close" if reason == "close" else "stop"
        if not self.cancel_reason or reason == "close":
            self.cancel_reason = reason
        return self.cancel_reason

    def mark_submit_started(self) -> None:
        if self.phase == PHASE_PREPARING:
            self.phase = PHASE_SUBMITTING

    def attach_turn(self, turn):
        self.turn = turn
        return turn

    def mark_accepted(self) -> None:
        if self.phase in (PHASE_PREPARING, PHASE_SUBMITTING):
            self.phase = PHASE_ACCEPTED

    def mark_cancelling(self, token) -> None:
        self.phase = PHASE_CANCELLING
        self.cancel_token = token

    def settle(self, lane) -> bool:
        if self.settled:
            return False
        self.settled = True
        self.phase = PHASE_SETTLED
        self.cancel_token = None
        if lane is not None and getattr(lane, "_active_dispatch", None) is self:
            lane._active_dispatch = None
        return True


__all__ = [
    "DispatchTicket",
    "PHASE_ACCEPTED",
    "PHASE_CANCELLING",
    "PHASE_PREPARING",
    "PHASE_SETTLED",
    "PHASE_SUBMITTING",
]
