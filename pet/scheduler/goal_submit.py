"""Goal delivery through the assistant's existing Harness connection."""
from __future__ import annotations


def make_goal_submit(app):
    def submit(goal_id, window, *, timeout_s):
        owner = getattr(app, "instance", None) or getattr(app, "win", None)
        panel = getattr(owner, "assistant_panel", None)
        lane = getattr(panel, "_harness_lane", None)
        if lane is None:
            return False, "goal_unavailable", "no_existing_harness_connection"
        bridge = lane.assistant()
        client = getattr(bridge, "_client", None)
        if client is None or getattr(client, "failure", None) is not None:
            return False, "goal_unavailable", "harness_connection_unavailable"
        reply = client.call(
            "goal.submitWindow", {"goalId": goal_id, "windowKey": window},
        )
        if not isinstance(reply, dict) or reply.get("accepted") is not True:
            return False, str((reply or {}).get("reason", "goal_submit_refused")), ""
        return True, "ok", str(reply.get("delivery", "queued"))
    return submit
