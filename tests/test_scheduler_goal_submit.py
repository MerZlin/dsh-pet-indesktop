from types import SimpleNamespace
from pet.scheduler.goal_submit import make_goal_submit


def test_missing_connection_is_an_honest_failure():
    assert make_goal_submit(SimpleNamespace())("g", "2026-11-16T10-00", timeout_s=1) == (
        False, "goal_unavailable", "no_existing_harness_connection"
    )


def test_existing_connection_gets_the_stable_window_and_refusal_is_preserved():
    calls = []
    class Client:
        failure = None
        def call(self, method, params):
            calls.append((method, params))
            return {"accepted": False, "reason": "goal_not_active"}
    bridge = SimpleNamespace(_client=Client())
    lane = SimpleNamespace(assistant=lambda: bridge)
    app = SimpleNamespace(win=SimpleNamespace(assistant_panel=SimpleNamespace(_harness_lane=lane)))
    outcome = make_goal_submit(app)("g", "2026-11-16T10-00", timeout_s=1)
    assert outcome == (False, "goal_not_active", "")
    assert calls == [("goal.submitWindow", {"goalId": "g", "windowKey": "2026-11-16T10-00"})]
