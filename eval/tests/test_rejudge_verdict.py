"""交付判据与预算判据是**两组**，而合法调用上限是"工作 + 收尾"（Astra 终审 P2）。

Astra 的 P2 说了两件事，这里各有一组用例：

* `judge` 把产物/终态/verifier 与 `maxModelCalls` 分开记：交付成功但调用数超上限，
  读起来是"预算超了"，不是"这一轮产品失败"（criteria 带 `delivery:` / `budget:` 前缀，
  `facts` 里另有 `deliveryOk` / `budgetOk`）；
* `real-smoke-pass` 的 spec 声明 `maxRequests = 4`，一轮合法的总调用上限因此是 **5**
  （4 次工作 + 1 次收尾）——5/5 全 pass，5/4 是"交付 pass、旧上限不够"，产物失败时
  即使预算合规也不能交付 pass。

最后两条打的是**已落盘的真实模型 bundle**（gpt-sol smoke）：只读文件重判，不再花请求，
而且原始 `real-run.json` 一个字节都不改。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from eval import verify
from eval.lanes.real import rejudge, run_one

#: 两份已落盘的真实模型证据（Astra 终审读的就是它们）。档案与 checkout 并排
#: （`dsh-pet-4.5/worktrees/<wt>` -> `dsh-pet-4.5/evidence/45`），所以从 `REPO` 推：
#: `REPO.parents[1]` 正好越过 `worktrees/` 那一层。写死成字面量的话，这两条断言描述的
#: 是某台机器的目录，而不是它们要读的档案。
EVIDENCE = REPO.parents[1] / "evidence" / "45"
BUDGET4_BUNDLE = EVIDENCE / ("real-model-2026-11-21-budget4/gpt-sol/real-smoke-pass/"
                             "real-smoke-pass/answer/real-run.json")
BUDGET_EXHAUSTED_BUNDLE = EVIDENCE / ("real-model-2026-11-21/gpt-sol/real-smoke-pass/"
                                      "real-smoke-pass/answer/real-run.json")


def _controls(verifier="pass", cause="normal"):
    return {"terminalExpectations": [{"applies": True, "outcome": cause, "holds": True}]}


def _bundle(verifier="pass", calls=5):
    return {"verifier": {"verdict": verifier, "exitCode": 0 if verifier == "pass" else 1},
            "usage": {"summary": {"modelCalls": calls}},
            "tap": {"requests": calls},
            "provider": {"realProviderCalls": calls},
            "leftoverProcesses": [], "secretsLeaked": False}


def _expect(cap=5):
    return {"cause": "normal", "verifier": "pass", "maxModelCalls": cap}


def _budgets(work_requests=4):
    return {"effective": {"maxRequests": work_requests, "maxTokens": 32768,
                          "wallClockMs": 120000}}


def test_five_calls_against_a_four_request_cap_is_a_budget_fact_not_a_product_failure():
    """5 次调用、上限 4（工作）：**交付通过**，只是一条预算事实越界。"""
    status, failed, facts = run_one.judge(
        _bundle(calls=5), _expect(cap=4), {}, _controls(), _budgets(work_requests=4))
    assert facts["deliveryOk"] is True, facts
    assert facts["budgetOk"] is True, (
        "4 次工作 + 1 次收尾 = 5 是合法上限，5 次调用不该判成超预算", facts)
    assert status == verify.PASS, failed
    # 声明上限被记录下来，读者看得到"旧上限写的是 4"。
    assert facts["declaredMaxModelCalls"] == 4
    assert facts["legalMaxModelCalls"] == 5


def test_five_calls_against_a_five_request_cap_passes_both_groups():
    status, failed, facts = run_one.judge(
        _bundle(calls=5), _expect(cap=5), {}, _controls(), _budgets(work_requests=4))
    assert status == verify.PASS, failed
    assert failed == []
    assert facts["deliveryOk"] is True and facts["budgetOk"] is True


def test_over_the_legal_cap_names_the_budget_group_and_leaves_delivery_green():
    """6 次调用：交付仍是通过的，红的是预算那一组，而且**带组名**。"""
    status, failed, facts = run_one.judge(
        _bundle(calls=6), _expect(cap=5), {}, _controls(), _budgets(work_requests=4))
    assert status == verify.FAIL
    assert facts["deliveryOk"] is True, "多花一次请求不代表活没干成"
    assert facts["budgetOk"] is False
    assert failed == ["budget:modelCalls:6>5"], failed


def test_a_failed_artifact_cannot_pass_even_when_the_budget_is_compliant():
    """产物失败 + 预算合规：交付那一组必须红（预算合规不能救交付）。"""
    status, failed, facts = run_one.judge(
        _bundle(verifier="fail", calls=4),
        {"cause": "normal", "verifier": "pass", "maxModelCalls": 5},
        {}, _controls(verifier="fail"), _budgets(work_requests=4))
    assert status == verify.FAIL
    assert facts["deliveryOk"] is False
    assert facts["budgetOk"] is True, "4 ≤ 5，预算这一组没有问题"
    assert failed and all(row.startswith("delivery:") for row in failed), failed


def test_the_suite_asset_states_the_legal_cap_as_work_plus_wrap_up():
    """`real-smoke-pass` 的 spec 声明 maxRequests=4 ⇒ 版本化资产里写的上限是 5。"""
    suite = json.loads((REPO / "eval/suites/real-smoke-pass.json").read_text(encoding="utf-8"))
    expect = suite["realSample"]["expect"]
    assert expect["maxModelCalls"] == 5, expect
    assert "wrap-up" in expect["maxModelCallsSource"], expect
    spec = json.loads((REPO / "eval/lanes/real/specs/answer.json").read_text(encoding="utf-8"))
    assert spec["budgets"]["maxRequests"] == 4, spec["budgets"]


# ------------------------------------------------------------------ 已落盘的真实 bundle
needs_bundle = pytest.mark.skipif(
    not BUDGET4_BUNDLE.is_file() or not BUDGET_EXHAUSTED_BUNDLE.is_file(),
    reason="the real-model evidence directory is not on this machine")


@needs_bundle
def test_the_original_verdict_is_left_exactly_as_it_was():
    """复判**不改历史**：原始 `real-run.json` 的 status / failedCriteria 一个字节不动。"""
    before = BUDGET4_BUNDLE.read_bytes()
    run = json.loads(before)
    derived = rejudge.rejudge(BUDGET4_BUNDLE)
    assert BUDGET4_BUNDLE.read_bytes() == before, "复判改了原始判定文件"
    assert derived["original"]["status"] == run["cell"]["status"] == "fail"
    assert derived["original"]["failedCriteria"] == ["modelCalls:5>4"]
    assert (BUDGET4_BUNDLE.parent / rejudge.REJUDGED_NAME).is_file()


@needs_bundle
def test_a_real_delivered_run_is_split_into_green_delivery_and_a_tight_old_cap():
    """真实 gpt-sol smoke（5 次调用、verifier 通过）：交付绿、预算按合法上限也是绿的。"""
    derived = rejudge.rejudge(BUDGET4_BUNDLE, write=False)
    assert derived["delivery"]["ok"] is True, derived["delivery"]
    assert derived["delivery"]["verifierVerdict"] == "pass"
    assert derived["budget"]["modelCalls"] == 5
    assert derived["budget"]["declaredMaxModelCalls"] == 4
    assert derived["budget"]["legalMaxModelCalls"] == 5
    assert derived["budget"]["ok"] is True
    assert derived["derivedStatus"] == verify.PASS, derived["criteria"]


@needs_bundle
def test_a_real_failed_verification_keeps_delivery_red_with_a_compliant_budget():
    """真实 gpt-sol smoke（verifier 失败 + 预算耗尽）：交付红，预算并不越界。"""
    derived = rejudge.rejudge(BUDGET_EXHAUSTED_BUNDLE, write=False)
    assert derived["delivery"]["ok"] is False, derived["delivery"]
    assert derived["delivery"]["verifierVerdict"] == "fail"
    assert derived["delivery"]["terminalState"] == "budget_exhausted"
    assert derived["budget"]["ok"] is True, derived["budget"]
    assert derived["derivedStatus"] == verify.FAIL
    assert derived["criteria"] and all(
        row.startswith("delivery:") for row in derived["criteria"]), derived["criteria"]
