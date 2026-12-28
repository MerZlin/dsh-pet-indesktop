import pytest

from pet.assistant import harness_lane, harness_session
from pet.harness_client import HarnessClient, HarnessRpcError, Submission
from tests.test_assistant_budget_top_up import _config, _spent_round_script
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
