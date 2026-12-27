import pytest

from pet.assistant import harness_lane, harness_session
from pet.harness_client import HarnessClient, HarnessRpcError, Submission
from tests.test_assistant_budget_top_up import _config, _panel, _spent_round_script
from tests.test_assistant_harness_panel import _pump
from tests.test_assistant_harness_w2_ui2a import view_of
from tests.test_assistant_panel import _pump_deferred
from tests.test_harness_client_support import (
    SCRIPT_LIMITS,
    harness_binary,
    isolated,
    write_script,
)
from tests.test_harness_projection import durable, terminal


@pytest.fixture
def live_panel(tmp_path):
    if harness_binary() is None:
        pytest.skip("pet-harness is not built")
    with isolated(tmp_path):
        config = _config(tmp_path)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("assistant_harness_verify", "off")
        config.set("assistant_harness_approval", "allow")
        panels = []

        def send(script):
            config.set("assistant_harness_script", str(script))
            assert config.save()
            panel = _panel(config)
            panels.append(panel)
            panel.set_input_text("读取笔记并回报。")
            panel.send_message()
            return panel, harness_lane.lane_for(panel)

        try:
            yield send, workspace
        finally:
            for panel in panels:
                harness_lane.close_lane(panel)
                panel.deleteLater()
            _pump_deferred()


def test_watchdog_publishes_the_confirmed_terminal_without_reconnect(
    live_panel, tmp_path, monkeypatch,
):
    send, _ = live_panel
    real_start = harness_session.HarnessTurn.start

    def start_at_deadline(turn):
        turn.terminal_timeout = 0.0
        return real_start(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "start", start_at_deadline)
    script = write_script(tmp_path, [{"text": "尚未开始输出", "delayMs": 60_000}])
    panel, lane = send(script)
    turn = lane.turn
    assert turn is not None
    assert _pump(lambda: (lane.last_view and lane.last_view.is_terminal) or lane.fault, 20)
    canonical = turn.canonical()
    with canonical.read_lock():
        assert canonical.terminal_turn_id == turn.harness_turn_id
        assert canonical.terminal_payload["quiescence"]["logicalResultSettled"]
        assert canonical.terminal_payload["quiescence"]["executionQuiescent"]
    assert "尚未确认" not in panel.state_text(), panel.state_text()
    assert lane.fault is None and not lane.can_reconnect()
    assert lane.last_view.terminal_state == "cancelled"
    assert lane.last_view.quiescence["logicalResultSettled"]
    assert lane.last_view.quiescence["executionQuiescent"]
    assert lane.last_view.harness_reason_codes[0]["code"] == "system_timeout"
    assert "等待超时，这一轮已停下" in panel.state_text()
    assert "按你的要求" not in lane.last_view.recovery_offer().title


def test_watchdog_keeps_the_delivered_answer_that_wins_the_cancel_race(live_panel, tmp_path, monkeypatch):
    send, _ = live_panel
    real_start = harness_session.HarnessTurn.start
    real_cancel = HarnessClient.cancel
    cancelled = []

    def start_at_deadline(turn):
        turn.terminal_timeout = 0.0
        return real_start(turn)

    def cancel_after_delivery(client, identity, **kwargs):
        delivered = client.wait_for_terminal(identity, timeout=15)
        cancelled.append(delivered.terminal_state)
        return real_cancel(client, identity, **kwargs)

    monkeypatch.setattr(harness_session.HarnessTurn, "start", start_at_deadline)
    monkeypatch.setattr(HarnessClient, "cancel", cancel_after_delivery)
    text = "真实脚本答复：笔记为空。"
    panel, lane = send(write_script(tmp_path, [{"text": text, "delayMs": 500}]))
    assert _pump(lambda: lane.fault or (lane.turn is None and lane.last_view), 20)
    assert "尚未确认" not in panel.state_text(), panel.state_text()
    assert cancelled == ["delivered_unverified"]
    assert lane.last_view.terminal_state == "delivered_unverified"
    assert lane.last_view.body == text
    assert lane.fault is None


def test_provider_and_finalization_timeouts_keep_their_own_visible_reasons():
    provider_detail = "model request exceeded its per-request timeout"
    final_detail = "the finalization-only call spent its transport window"
    provider = view_of(terminal(1, "failed", [{"code": "provider_error", "detail": provider_detail}]))
    final = view_of(terminal(1, "failed", [{"code": "finalization_timeout", "detail": final_detail}]))
    assert provider.summary != final.summary
    assert "服务商" in provider.summary and "超时" in provider.summary
    assert "最后一步" in final.summary
    assert provider_detail in provider.summary_detail
    assert final_detail in final.summary_detail


@pytest.mark.parametrize("code", ["provider_error", "finalization_timeout"])
@pytest.mark.parametrize("verdict", ["verified", "failed"])
def test_request_timeout_does_not_erase_the_independent_verification_verdict(code, verdict):
    detail = "model request exceeded its per-request timeout; evidence is recorded separately"
    digest = "sha256:" + "1" * 64
    view = view_of(
        durable("verification_evidence", {
            "verificationId": "verification:t1", "verdict": verdict,
            "verifierIndependence": "separate_process", "verificationResultDigest": digest,
            "verificationResultRef": {"blobId": f"blob:{digest}", "digest": digest,
                                      "totalBytes": 1, "durability": "fsynced"},
        }, 1),
        terminal(2, "failed", [{"code": code, "detail": detail}], verificationId="verification:t1"),
    )
    assert ("产物已核对" in view.summary) == (verdict == "verified"), view.summary
    assert detail in view.summary_detail
    assert view.terminal_state == "failed"


def test_request_and_token_budget_exhaustion_have_distinct_visible_reasons():
    requests_detail = "32 model requests used against a 32 request budget"
    tokens_detail = "5000000 tokens used against a 4194304 token budget"
    requests = view_of(terminal(1, "budget_exhausted", [
        {"code": "budget_user_limit", "detail": requests_detail}]))
    tokens = view_of(terminal(1, "budget_exhausted", [
        {"code": "budget_tokens", "detail": tokens_detail}]))
    assert requests.summary != tokens.summary
    assert "请求次数" in requests.summary and requests_detail in requests.summary_detail
    assert "token" in tokens.summary and tokens_detail in tokens.summary_detail


@pytest.mark.parametrize("budget", ["explicit-token-limit", "request-limit"])
def test_budget_card_matches_the_real_engine(live_panel, tmp_path, monkeypatch, budget):
    send, workspace = live_panel
    explicit = budget == "explicit-token-limit"
    tokens = budget != "request-limit"
    if explicit:
        monkeypatch.setattr(harness_session, "extra_args", lambda config: ("--budget-tokens", "100000"))
    else:
        monkeypatch.setattr(harness_session, "extra_args", lambda config: ("--max-requests", "1"))
    note = workspace / "note.txt"
    note.write_text("budget evidence", encoding="utf-8")
    turns = _spent_round_script(note, requests=1)
    if tokens:
        # 显式 --budget-tokens 100000 被这一轮用量超过；默认不再有按上下文窗口推导的 token 闸门。
        turns[0].update(inputTokens=SCRIPT_LIMITS["contextWindow"] * 32 + 1,
                        outputTokens=1)
    panel, lane = send(write_script(tmp_path, turns))
    assert _pump(lambda: lane.turn is None and lane.last_view and lane.last_view.is_terminal, 25)
    view = lane.last_view
    assert view.terminal_state == "budget_exhausted", (view.harness_reason_codes, view.usage, view.body)
    assert view.harness_reason_codes[0]["code"] == ("budget_tokens" if tokens else "budget_user_limit")
    assert ("token" if tokens else "请求次数") in panel.state_text()
    assert view.harness_reason_codes[0]["detail"] in panel.state_label.toolTip()
    assert lane.top_up_grant() is None
    assert not (tmp_path / "store" / "budget-top-up.jsonl").exists()
    if explicit:
        assert lane._top_up_card is None, lane._top_up_card.action_button.text()
        assert "追加不适用" in panel.state_text(), panel.state_text()
        assert "调整上限或新开一轮" in panel.state_text()
        assistant = lane.assistant()
        with pytest.raises(HarnessRpcError) as caught:
            assistant.client().submit(Submission(assistant.identity(view.session_id), "submission:probe", {
                "text": "explicit gate probe", "budgetTopUp": {
                    "stoppedTurnId": view.turn_id, "requests": 8,
                    "wallClockMs": 600_000, "requestedBy": "user",
                },
            }))
        assert caught.value.data["reason"] == "token_gate_is_the_callers"
    else:
        assert lane._top_up_card is not None
        assert lane._top_up_card.detail_label.text() == "达到本轮追加的请求上限"
        assert "budget_user_limit" not in lane._top_up_card.detail_label.text()
        assert "model requests used" not in lane._top_up_card.detail_label.text()
        lane._top_up_card.action_button.click()
        assert _pump(lambda: lane.turn is None and lane.top_up_grant() is not None, 20)
        assert (tmp_path / "store" / "budget-top-up.jsonl").is_file()
