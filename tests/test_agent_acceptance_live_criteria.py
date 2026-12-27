# -*- coding: utf-8 -*-
"""B 层「真模型联网查资料」的判分口径：**任何一次失败都不算成功，一次自愈不算失败**。

`_live_research` 原来要求**每一次** web 调用都 ok（`scenarios_module._ok(web)`）。
离线 A 层可以这么判——那里脚本固定只发两条调用；但真模型会自己决定试几次：
2026-10-31 实测 `B-LIVE-03` 发了 8 次联网调用，其中一次抓到
`web_fetch_failed`（60s 超时），模型改抓 python.org 后给出了带来源的回答，
产物完全成立，判据却整条判红。

正确口径是两边都要收紧，而不是放宽：

* 一次都没成功 → 不成立（没有真实结果，不许靠叙述过关）；
* 有失败但**不带原因码** → 不成立（静默失败不可诊断）；
* 有一次成功 + 每次失败都有码 + 回答里有真实链接 → 成立。
"""

from __future__ import annotations

from scripts import agent_acceptance_live as live


def _row(tool: str, ok: bool, code: str = "") -> dict:
    return {"tool": tool, "ok": ok, "code": code, "duration_ms": 1.0, "args": {}}


def _by_name(checks) -> dict[str, object]:
    return {check.name: check for check in checks}


def test_a_retry_after_one_failed_fetch_still_counts_as_success():
    """模型自愈一次抓取失败：有真实结果 + 失败带原因码 → 通过。"""
    rows = [
        _row("web_search", True),
        _row("web_fetch", False, "web_fetch_failed"),
        _row("web_fetch", True),
    ]
    checks = _by_name(live._research_checks(rows, "来源：https://www.python.org/downloads/"))
    assert checks["至少一次联网调用拿到了真实结果"].ok is True
    assert checks["失败的联网调用都带了原因码（不许静默失败）"].ok is True
    assert checks["最终回答里有链接"].ok is True
    assert all(check.ok for check in checks.values()), {
        name: (check.ok, check.detail) for name, check in checks.items()
    }


def test_every_call_failing_is_still_a_failure():
    """一次都没成功：叙述再好也不能算通过（这是产品缺口，不是模型风格）。"""
    rows = [_row("web_search", False, "tool_timeout"), _row("web_fetch", False, "web_fetch_failed")]
    checks = _by_name(live._research_checks(rows, "我查到了，来源：https://example.invalid/x"))
    assert checks["至少一次联网调用拿到了真实结果"].ok is False


def test_a_failure_without_a_reason_code_is_a_failure():
    """静默失败（ok=False 但没有 code）不可诊断，判红。"""
    rows = [_row("web_search", True), _row("web_fetch", False, "")]
    checks = _by_name(live._research_checks(rows, "来源：https://example.invalid/x"))
    assert checks["失败的联网调用都带了原因码（不许静默失败）"].ok is False


def test_no_web_call_at_all_is_a_failure():
    """模型压根没联网：不能拿"回答里有链接"顶替真实检索。"""
    checks = _by_name(live._research_checks([], "来源：https://example.invalid/x"))
    assert checks["真模型调用了联网工具"].ok is False
    assert checks["至少一次联网调用拿到了真实结果"].ok is False


def test_an_answer_without_a_link_is_a_failure():
    """有真实结果但没给出来源：交付不完整，判红。"""
    checks = _by_name(live._research_checks([_row("web_search", True)], "查到了，没说在哪"))
    assert checks["最终回答里有链接"].ok is False
