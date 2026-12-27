"""Goal delivery through the assistant's existing Harness connection."""
from __future__ import annotations

from . import engine


def make_goal_submit(app):
    def submit(goal_id, window, *, timeout_s):
        try:
            owner = getattr(app, "instance", None) or getattr(app, "win", None)
            panel = getattr(owner, "assistant_panel", None)
            lane = getattr(panel, "_harness_lane", None)
            if lane is None:
                return False, engine.GOAL_UNAVAILABLE, "no_existing_harness_connection"
            bridge = lane.assistant()
            client = getattr(bridge, "_client", None)
        except Exception as exc:  # noqa: BLE001 - 写前准备失败：尚未进入 client.call
            return False, engine.GOAL_UNAVAILABLE, f"{type(exc).__name__}"
        if client is None or getattr(client, "failure", None) is not None:
            return False, engine.GOAL_UNAVAILABLE, "harness_connection_unavailable"
        reply = client.call(
            "goal.submitWindow", {"goalId": goal_id, "windowKey": window},
            timeout=timeout_s,
        )
        if not isinstance(reply, dict) or reply.get("accepted") is not True:
            return False, str((reply or {}).get("reason", "goal_submit_refused")), ""
        return True, "ok", str(reply.get("delivery", "queued"))
    return submit
