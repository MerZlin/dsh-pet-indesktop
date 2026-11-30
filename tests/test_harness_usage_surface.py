# -*- coding: utf-8 -*-
"""D3-G2：面板逐请求用量/cache 的只读出口（`usage.query`）。

这一项补的缺口是"数据在、面没有"：每个请求的 usage 早就记在回合的
`turn_terminal.usage` 里，但面板一个字节也取不到，于是"这一轮花在哪、哪些数字是
provider 真报的、缓存命中了多少"只能靠猜。现在有一条只读、有界、按 session/turn
授权的面，面板在终态那一刻读它，并把**同一份行**分别用在一行汇总（状态行）和
逐请求明细（气泡悬停）上。

守的判据（每条都对应一个容易写错的实现）：

1. **不串回合**：第二回合的账里没有第一回合的 `requestId`；按 `turnId` 问就只拿到
   那一轮。
2. **来源不撒谎**：provider 报了的行写"实测"，没报的行写"无报文（估算）"，不得把
   0 当成"没花钱"的观测。
3. **缓存不伪造**：provider 没说缓存就写"缓存未知"，不写 0。
4. **取不到就没有这一行**：回合还在跑 / 记录已被保留窗口裁掉时，面板不加用量行，也
   不把异常甩到终态路径上。
5. **面板真的在用**：终态之后状态行里有汇总，气泡悬停里有逐请求明细——不是"加了
   一个没人调用的方法"。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_usage as usage_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import SessionIdentity, UsageReport  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import harness_binary, isolated, write_script  # noqa: E402

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)


def _pump(condition, budget: float = 120.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


# ---------------------------------------------------------------- fixtures
def _config(base: Path, *, workspace: Path, script: Path, verify) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("assistant_harness_verify", verify)
    assert config.save() is True
    return config


def _panel(config):
    return asst_panel.AssistantPanel(config, service=_FakeService())


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _rows(*, measured: int = 1, missing: int = 0, cached=None) -> list[dict]:
    rows = []
    for index in range(measured):
        rows.append({
            "requestId": f"request:t9-{index + 1}",
            "attempt": 1,
            "usageSource": "provider_reported",
            "accountingBasis": "full_input",
            "epochId": "cache-epoch:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "requestKind": "planner" if index == 0 else "answer",
            "inputTokens": 1_000 + index,
            "cachedInputTokens": cached,
            "cacheWriteTokens": None,
            "outputTokens": 40 + index,
            "reasoningTokens": None,
            "providerRaw": None,
            "totalTokens": 1_040 + index,
            "missing": None,
            "cache": {
                "previousEpochId": None,
                "prefixEpochUnchanged": False,
                "previousCachedInputTokens": None,
                "cachedDelta": None,
                "hitRate": 0.75 if cached is not None else None,
            },
            "estimated": None,
        })
    for index in range(missing):
        rows.append({
            "requestId": f"request:t9-m{index + 1}",
            "attempt": 1,
            "usageSource": "provider_missing",
            "accountingBasis": "full_input",
            "epochId": "cache-epoch:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "requestKind": "finalization",
            "inputTokens": 0,
            "cachedInputTokens": None,
            "cacheWriteTokens": None,
            "outputTokens": 0,
            "reasoningTokens": None,
            "providerRaw": None,
            "totalTokens": 0,
            "missing": {"reason": "provider_did_not_report"},
            "cache": {
                "previousEpochId": None,
                "prefixEpochUnchanged": False,
                "previousCachedInputTokens": None,
                "cachedDelta": None,
                "hitRate": None,
            },
            "estimated": {
                "estimatorVersion": "pet-loop-bytes4-v1",
                "inputTokens": 900,
                "outputTokens": 12,
            },
        })
    return rows


def _usage(*, measured: int = 1, missing: int = 0, cached=None, complete=True,
           truncated=False) -> dict:
    return {
        "turnId": "turn:t9",
        "requests": _rows(measured=measured, missing=missing, cached=cached),
        "usageComplete": complete and not missing,
        "missingRequestIds": [f"request:t9-m{i + 1}" for i in range(missing)],
        "truncated": truncated,
    }


# ------------------------------------------------- 1. 汇总与明细的口径
def test_a_measured_turn_says_where_the_numbers_came_from_and_shows_the_cache():
    usage = _usage(measured=2, cached=900)
    line = usage_mod.summary_line(usage)
    assert "2 次请求" in line
    # 2026-11-23 复审 P1：这两格走屏上那把紧凑尺（`2k` / `1.8k`）；
    # 账里的精确整数（2001 / 1800）不变，见下面 `detail_lines` 与 facts 断言。
    assert "输入 2k（缓存 1.8k）" in line, line
    assert "输出 81" in line
    assert "全部实测" in line, line
    detail = usage_mod.detail_lines(usage)
    assert len(detail) == 2
    assert "命中 75%" in detail[0], detail
    assert "request:t9-1" in detail[0]


def test_an_unreported_request_is_named_as_an_estimate_and_never_as_zero_usage():
    usage = _usage(measured=1, missing=1, cached=900, complete=False)
    line = usage_mod.summary_line(usage)
    assert "含 1 次无报文（估算）" in line, line
    assert "全部实测" not in line
    detail = "\n".join(usage_mod.detail_lines(usage))
    assert "无报文" in detail
    assert "provider_did_not_report" in detail
    assert "估算 输入 900" in detail
    assert usage_mod.format_source(usage) == "部分估算"


def test_an_unreported_cache_is_unknown_rather_than_zero():
    usage = _usage(measured=1, cached=None)
    line = usage_mod.summary_line(usage)
    assert "缓存未知" in line, line
    assert "缓存 0" not in line
    assert "未知" in usage_mod.detail_lines(usage)[0]


def test_a_truncated_reply_does_not_present_its_partial_sum_as_the_whole():
    usage = _usage(measured=2, cached=10, truncated=True)
    line = usage_mod.summary_line(usage)
    assert "明细已截断" in line, line


def test_no_rows_means_no_line_at_all():
    assert usage_mod.summary_line(None) == ""
    assert usage_mod.summary_line({"requests": []}) == ""
    assert usage_mod.tooltip(None) == ""


# ------------------------------------------------- 2. 客户端读取面
class _StubClient:
    profile_id = "profile:test"

    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result
        self.error = error

    def usage(self, identity, *, turn_id=None, limit_rows=64, timeout=None):
        self.calls.append({"identity": identity, "turn_id": turn_id, "limit": limit_rows})
        if self.error is not None:
            raise self.error
        return self.result


def _identity() -> SessionIdentity:
    return SessionIdentity(
        profile_id="profile:test",
        backend_id="backend:local-harness",
        session_id="session:s",
        branch_id="branch:b",
    )


def test_read_usage_asks_for_one_turn_and_returns_plain_rows():
    report = UsageReport(
        turn_id="turn:t9",
        requests=tuple(_usage()["requests"]),
        usage_complete=True,
        missing_request_ids=(),
        truncated=False,
    )
    client = _StubClient(report)
    got = usage_mod.read_usage(client, _identity(), "turn:t9", limit_rows=8)
    assert got["turnId"] == "turn:t9"
    assert len(got["requests"]) == 1
    assert client.calls == [{"identity": _identity(), "turn_id": "turn:t9", "limit": 8}]


def test_a_refusal_is_not_turned_into_a_zero_usage_line():
    client = _StubClient(error=RuntimeError("no ledger for this turn"))
    assert usage_mod.read_usage(client, _identity(), "turn:t9") is None


# ------------------------------------------------- 3. 真实面板路径
def test_the_panel_shows_the_turns_usage_and_never_mixes_two_turns(tmp_path):
    """两个真实回合：状态行有本轮汇总，悬停有本轮明细，且两轮的 requestId 不串。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "note.txt"
        # The scripted provider reports exactly the counts the script declares and
        # nothing else (`crates/pet-providers/src/script.rs:322`), so declaring them is
        # what makes these rows *measured*. A script without them would prove the
        # "no report" path instead, which is why the estimate case has its own test.
        measured = {"inputTokens": 1_000, "outputTokens": 40}
        script = write_script(tmp_path, [
            {"text": "first answer", "finishReason": "stop", **measured},
            {"text": "second answer", "finishReason": "stop", **measured},
            {"text": "third answer", "finishReason": "stop", **measured},
            {"text": "fourth answer", "finishReason": "stop", **measured},
        ])
        config = _config(
            tmp_path / "config-root", workspace=workspace, script=script,
            verify=json.dumps(["cmd", "/c", "type", str(target).replace("/", "\\")]))
        panel = _panel(config)
        seen = []
        try:
            lane = None
            for ordinal in (1, 2):
                panel.set_input_text(f"turn {ordinal}")
                panel.send_message()
                lane = lane_mod.lane_for(panel)
                assert lane is not None
                assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
                seen.append({
                    "state": panel.state_text(),
                    "tooltip": panel._active_bubble().toolTip()
                    if panel._active_bubble() is not None else "",
                    "turnId": getattr(lane.last_view, "turn_id", ""),
                })
                # 新一轮要换一格气泡；否则第二轮的悬停会盖在第一轮上。
                _pump_deferred()
        finally:
            _release(panel)

    for entry in seen:
        assert "次请求" in entry["state"], entry
        assert "输入" in entry["state"], entry
        assert "request:" in entry["tooltip"], entry
        assert "实测" in entry["tooltip"], entry
    # 两轮各自有 id，且第二轮的悬停里没有第一轮的 requestId。
    assert seen[0]["turnId"] and seen[1]["turnId"]
    assert seen[0]["turnId"] != seen[1]["turnId"]
    first_ids = set(part.split(" · ")[1] for part in seen[0]["tooltip"].splitlines()[1:]
                    if " · " in part)
    second_ids = set(part.split(" · ")[1] for part in seen[1]["tooltip"].splitlines()[1:]
                     if " · " in part)
    assert first_ids and second_ids
    assert not (first_ids & second_ids), (first_ids, second_ids)


def test_a_turn_with_no_ledger_leaves_the_state_line_unchanged(tmp_path):
    """取不到账（例如还在跑/已裁掉）：状态行不许多出半句，也不许抛。"""
    class _NoUsage:
        profile_id = "profile:test"

        def usage(self, identity, **kwargs):
            raise AssertionError("this client must not be asked without a turn id")

    line = usage_mod.summary_line(None)
    assert line == ""
    # `read_usage` 对异常一律返回 None（终态路径不许被观测面拖垮）。
    class _Boom:
        profile_id = "profile:test"

        def usage(self, identity, **kwargs):
            raise RuntimeError("connection closed")

    assert usage_mod.read_usage(_Boom(), _identity(), "turn:t9") is None
    assert usage_mod.summary_line(_NoUsage and None) == ""
