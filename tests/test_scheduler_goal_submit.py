import json
from types import SimpleNamespace

import pytest

from pet.harness_client.client import HarnessClient, HarnessTimeout
from pet.scheduler.goal_submit import make_goal_submit
from pet.scheduler.harness_action import SUBMIT_WAIT_S, HarnessGoalAction


def test_goal_wait_controls_rpc_reply_budget_only_for_that_call():
    waits = []

    def write(frame):
        pending, = client._pending.values()
        pending.event.wait = waits.append

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=17)
    bridge = SimpleNamespace(_client=client)
    lane = SimpleNamespace(assistant=lambda: bridge)
    app = SimpleNamespace(win=SimpleNamespace(assistant_panel=SimpleNamespace(_harness_lane=lane)))
    submit = make_goal_submit(app)
    decision = SimpleNamespace(planned_utc="2026-11-16T10:00:00+00:00")
    reports = []
    for options in ({"wait_s": 0.25}, {"wait_s": 4}, {}):
        action = HarnessGoalAction(submit, spawn=lambda name, run: run(), **options)
        action.dispatch({"goal_id": "g"}, decision, on_done=reports.append)
    with pytest.raises(HarnessTimeout):
        client.call("ping")
    assert waits == [0.25, 4, SUBMIT_WAIT_S, 17]
    assert [report.detail for report in reports] == ["HarnessTimeout"] * 3
    assert {(report.status, report.code) for report in reports} == {
        ("outcome_unknown", "goal_outcome_unknown")
    }


def test_missing_connection_is_an_honest_failure():
    assert make_goal_submit(SimpleNamespace())("g", "2026-11-16T10-00", timeout_s=1) == (
        False, "goal_unavailable", "no_existing_harness_connection"
    )


def test_existing_connection_gets_the_stable_window_and_refusal_is_preserved():
    calls = []
    class Client:
        failure = None
        def call(self, method, params, *, timeout):
            assert timeout == 1
            calls.append((method, params))
            return {"accepted": False, "reason": "goal_not_active"}
    bridge = SimpleNamespace(_client=Client())
    lane = SimpleNamespace(assistant=lambda: bridge)
    app = SimpleNamespace(win=SimpleNamespace(assistant_panel=SimpleNamespace(_harness_lane=lane)))
    outcome = make_goal_submit(app)("g", "2026-11-16T10-00", timeout_s=1)
    assert outcome == (False, "goal_not_active", "")
    assert calls == [("goal.submitWindow", {"goalId": "g", "windowKey": "2026-11-16T10-00"})]


def test_preconnection_failure_is_a_structured_prewrite_failure():
    class Lane:
        def assistant(self):
            raise RuntimeError("lane is not ready")

    lane = Lane()
    app = SimpleNamespace(win=SimpleNamespace(assistant_panel=SimpleNamespace(_harness_lane=lane)))
    assert make_goal_submit(app)("g", "2026-11-16T10-00", timeout_s=1) == (
        False, "goal_unavailable", "RuntimeError"
    )


def _goal_app(client):
    bridge = SimpleNamespace(_client=client)
    lane = SimpleNamespace(assistant=lambda: bridge)
    return SimpleNamespace(win=SimpleNamespace(assistant_panel=SimpleNamespace(_harness_lane=lane)))


def _goal_report(submit):
    reports = []
    decision = SimpleNamespace(planned_utc="2026-11-16T10:00:00+00:00")
    HarnessGoalAction(submit, spawn=lambda name, run: run()).dispatch(
        {"goal_id": "g"}, decision, on_done=reports.append
    )
    return reports[0]


def test_call_prewrite_close_is_structured_submit_not_sent():
    from pet.harness_client.client import SubmitNotSent
    from pet.harness_client.errors import HarnessTransportClosed

    client = HarnessClient(SimpleNamespace(write=lambda frame: None), request_timeout=1)
    client._closed.set()
    with pytest.raises(HarnessTransportClosed) as raised:
        client.call("goal.submitWindow", {"goalId": "g", "windowKey": "w"})
    assert isinstance(raised.value, SubmitNotSent)
    assert getattr(raised.value, "written", None) is None


def test_goal_submit_window_prewrite_closed_through_real_call_is_failed():
    from pet.harness_client.errors import HarnessTransportClosed

    writes = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=1)
    client._closed.set()
    report = _goal_report(make_goal_submit(_goal_app(client)))
    assert writes == []
    assert (report.status, report.code, report.detail) == (
        "failed", "goal_submit_error", "SubmitNotSent"
    )


def test_goal_submit_window_write_phase_close_keeps_original_exception():
    from pet.harness_client.errors import HarnessTransportClosed

    def write(frame):
        raise HarnessTransportClosed("write failed mid-frame")

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=1)
    report = _goal_report(make_goal_submit(_goal_app(client)))
    assert (report.status, report.code, report.detail) == (
        "outcome_unknown", "goal_outcome_unknown", "HarnessTransportClosed"
    )


def test_goal_submit_window_post_write_close_through_real_call_is_unknown():
    from pet.harness_client.errors import HarnessTransportClosed

    holder = {}

    def write(frame):
        client = holder["client"]
        key, pending = next(iter(client._pending.items()))
        client._settle_pending(
            key, pending, error=HarnessTransportClosed("closed after write")
        )

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=1)
    holder["client"] = client
    report = _goal_report(make_goal_submit(_goal_app(client)))
    assert (report.status, report.code, report.detail) == (
        "outcome_unknown", "goal_outcome_unknown", "HarnessTransportClosed"
    )


def test_history_invalidate_ack_callback_is_preserved_through_call():
    seen = []
    frames = []

    def write(frame):
        frames.append(frame)
        request = json.loads(frame.decode("utf-8").splitlines()[0])
        client._dispatch({"id": request["id"], "result": {"invalidated": True}})

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=1)
    client._accept_history_ack = lambda result, request: seen.append((result, request))
    params = {"identity": {"profileId": "profile:test"}, "mode": "clear"}
    result = client.call("history.invalidate", params)
    assert result == {"invalidated": True}
    assert seen == [({"invalidated": True}, params)]
    assert json.loads(frames[0].decode("utf-8").splitlines()[0])["method"] == "history.invalidate"


def test_goal_submit_window_prewrite_backpressure_is_failed_without_any_write():
    import threading
    import time

    from pet.harness_client.errors import HarnessBackpressure

    writes = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=1)
    client._write_lock.acquire()
    reports = []

    def run():
        reports.append(_goal_report(make_goal_submit(_goal_app(client))))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 2
        while not client._pending and time.monotonic() < deadline:
            time.sleep(0.005)
        assert client._pending, "call did not reach the write lock"
        client._publish_failure(HarnessBackpressure("the client event queue is full"))
    finally:
        client._write_lock.release()
    worker.join(2)
    assert not worker.is_alive()
    assert writes == []
    assert (reports[0].status, reports[0].code, reports[0].detail) == (
        "failed", "goal_submit_error", "HarnessBackpressure"
    )


def test_goal_submit_window_postwrite_backpressure_remains_unknown():
    from pet.harness_client.errors import HarnessBackpressure

    writes = []
    holder = {}

    def write(frame):
        writes.append(frame)
        holder["client"]._publish_failure(HarnessBackpressure("the client event queue is full"))

    client = HarnessClient(SimpleNamespace(write=write), request_timeout=1)
    holder["client"] = client
    report = _goal_report(make_goal_submit(_goal_app(client)))
    assert len(writes) == 1
    assert (report.status, report.code, report.detail) == (
        "outcome_unknown", "goal_outcome_unknown", "HarnessBackpressure"
    )


def test_call_prewrite_backpressure_keeps_type_and_reports_not_sent():
    from pet.harness_client.errors import HarnessBackpressure

    client = HarnessClient(
        SimpleNamespace(write=lambda frame: pytest.fail("write must not run")),
        request_timeout=1,
    )
    client._failure = HarnessBackpressure("the client event queue is full")
    with pytest.raises(HarnessBackpressure) as raised:
        client.call("goal.submitWindow", {"goalId": "g", "windowKey": "w"})
    assert isinstance(raised.value, HarnessBackpressure)
    assert getattr(raised.value, "attempted", None) is False
    assert getattr(raised.value, "not_sent", None) is True


def test_submit_prewrite_backpressure_keeps_type_and_reports_not_sent():
    from pet.harness_client.errors import HarnessBackpressure
    from pet.harness_client.identity import SessionIdentity, Submission

    client = HarnessClient(
        SimpleNamespace(write=lambda frame: pytest.fail("write must not run")),
        request_timeout=1,
    )
    client.hello = SimpleNamespace(instance_id="instance:test", instance_epoch=1)
    client._failure = HarnessBackpressure("the client event queue is full")
    identity = SessionIdentity(
        "profile:test", "backend:local-harness", "session:1", "branch:1"
    )
    with pytest.raises(HarnessBackpressure) as raised:
        client.submit(Submission(identity, "submission:abc123", {"text": "hi"}))
    assert isinstance(raised.value, HarnessBackpressure)
    assert getattr(raised.value, "attempted", None) is False
    assert getattr(raised.value, "not_sent", None) is True
