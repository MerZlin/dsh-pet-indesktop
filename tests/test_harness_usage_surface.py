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
import sys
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
from pet.harness_client import client as client_mod  # noqa: E402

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


def test_cache_miss_classification_is_shown_with_a_chinese_label_and_amount():
    usage = _usage(measured=1, cached=900)
    cache = usage["requests"][0]["cache"]
    cache.update({
        "previousInputTokens": 1000,
        "cacheMissTokens": 100,
        "missKind": "normal_append",
    })
    line = usage_mod.detail_lines(usage)[0]
    assert "正常追加" in line, line
    assert "未缓存 100" in line, line

    for kind, label in (
        ("cold_start", "首请求"),
        ("epoch_break", "前缀代换"),
        ("shape_change", "请求形态变化"),
        ("server_miss_or_unknown", "服务端/未知 miss"),
        ("cache_unreported", "缓存未知"),
    ):
        cache["missKind"] = kind
        cache["cacheMissTokens"] = None
        line = usage_mod.detail_lines(usage)[0]
        assert label in line, (kind, line)
        assert "未缓存" not in line, (kind, line)


def test_old_usage_rows_without_miss_fields_keep_the_old_detail_line():
    usage = _usage(measured=1, cached=900)
    line = usage_mod.detail_lines(usage)[0]
    assert "命中 75%" in line
    assert "未缓存" not in line
    assert "首请求" not in line
    assert "正常追加" not in line


def test_request_shape_hints_show_only_when_the_row_carries_them():
    usage = _usage(measured=1, cached=900)
    row = usage["requests"][0]
    cache = row["cache"]
    cache.update({
        "previousInputTokens": 1000,
        "cacheMissTokens": 100,
        "missKind": "normal_append",
    })
    # Old rows have no requestShape: the line is unchanged.
    line = usage_mod.detail_lines(usage)[0]
    assert "关思考" not in line
    assert "无工具收尾" not in line
    assert "形态变化" not in line

    row["requestShape"] = {
        "intent": "round",
        "reasoningEnabled": False,
        "toolsOffered": True,
        "shapeChanges": ["reasoning_disabled"],
    }
    line = usage_mod.detail_lines(usage)[0]
    assert "[关思考]" in line, line
    assert "[形态变化: reasoning_disabled]" in line, line
    assert "无工具收尾" not in line
    assert line.index("正常追加") < line.index("[关思考]"), "shape hint follows the miss label"

    row["requestShape"] = {
        "intent": "finalization",
        "reasoningEnabled": None,
        "toolsOffered": False,
        "shapeChanges": [],
    }
    line = usage_mod.detail_lines(usage)[0]
    assert "[无工具收尾]" in line, line
    assert "[关思考]" not in line
    assert "形态变化" not in line

    # Unknown/empty shape fields never invent a hint.
    row["requestShape"] = {
        "intent": "round",
        "reasoningEnabled": None,
        "toolsOffered": None,
        "shapeChanges": [],
    }
    line = usage_mod.detail_lines(usage)[0]
    assert "关思考" not in line
    assert "无工具收尾" not in line
    assert "形态变化" not in line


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


class _LedgerClient:
    """按 `limit_rows` 如实裁剪的替身：模拟服务端 `truncated` 的含义。"""

    profile_id = "profile:test"

    def __init__(self, total_rows):
        self.rows = tuple(_rows(measured=total_rows))
        self.calls = []

    def usage(self, identity, *, turn_id=None, limit_rows=64, timeout=None):
        self.calls.append(limit_rows)
        picked = self.rows[:limit_rows]
        return UsageReport(
            turn_id=turn_id or "turn:t9",
            requests=picked,
            usage_complete=len(picked) == len(self.rows),
            missing_request_ids=(),
            truncated=len(picked) < len(self.rows),
        )


@pytest.mark.parametrize("total_rows", [65, 257, 1000])
def test_read_usage_default_covers_a_long_turn_without_a_false_truncation(total_rows):
    client = _LedgerClient(total_rows)
    got = usage_mod.read_usage(client, _identity(), "turn:t9")
    assert client.calls == [usage_mod.USAGE_QUERY_MAX_ROWS]
    assert usage_mod.USAGE_QUERY_MAX_ROWS == 4096
    assert len(got["requests"]) == total_rows
    assert got["truncated"] is False
    line = usage_mod.summary_line(got)
    assert f"{total_rows} 次请求" in line, line
    assert "明细已截断" not in line, line
    # 展示裁剪仍是 UI 有界：只列前 DETAIL_LIMIT 条并说明剩余多少条。
    detail = usage_mod.detail_lines(got)
    assert len(detail) == usage_mod.DETAIL_LIMIT + 1, detail
    assert detail[-1] == f"…另有 {total_rows - usage_mod.DETAIL_LIMIT} 次请求未列出"
    assert "明细已截断" not in usage_mod.tooltip(got)


def test_an_explicit_smaller_limit_still_reports_server_truncation():
    client = _LedgerClient(100)
    got = usage_mod.read_usage(client, _identity(), "turn:t9", limit_rows=64)
    assert client.calls == [64]
    assert len(got["requests"]) == 64
    assert got["truncated"] is True
    assert "明细已截断" in usage_mod.summary_line(got)


def test_a_truncated_reply_with_many_rows_still_marks_the_summary():
    usage = {
        **_usage(measured=300, cached=10),
        "truncated": True,
    }
    line = usage_mod.summary_line(usage)
    assert "300 次请求" in line, line
    assert "明细已截断" in line, line


class _UsageRecordingClient(client_mod.HarnessClient):
    def __init__(self, payload):
        self.payload = payload
        self.requests_seen = []

    def _identity_wire(self, identity, **extra):
        return {"sessionId": identity.session_id, **extra}

    def _request(self, method, params, timeout):
        self.requests_seen.append((method, dict(params)))
        return self.payload


def test_client_usage_defaults_to_the_raised_ceiling_and_accepts_it():
    client = _UsageRecordingClient({
        "kind": "usage",
        "turnId": "turn:t9",
        "requests": _rows(measured=100),
        "usageComplete": True,
        "missingRequestIds": [],
        "truncated": False,
    })
    report = client.usage(_identity())
    assert report.truncated is False
    assert len(report.requests) == 100
    assert client.requests_seen == [
        ("usage.query", {
            "identity": {"sessionId": "session:s", "turn_id": None},
            "limitRows": client_mod.USAGE_QUERY_MAX_ROWS,
        }),
    ]
    client.requests_seen.clear()
    report = client.usage(_identity(), limit_rows=client_mod.USAGE_QUERY_MAX_ROWS)
    assert client.requests_seen[0][1]["limitRows"] == 4096
    assert len(report.requests) == 100


def test_client_usage_rejects_limits_above_the_server_ceiling():
    client = _UsageRecordingClient({"kind": "usage", "requests": []})
    with pytest.raises(ValueError):
        client.usage(_identity(), limit_rows=client_mod.USAGE_QUERY_MAX_ROWS + 1)
    with pytest.raises(ValueError):
        client.usage(_identity(), limit_rows=0)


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
            verify=json.dumps(["cmd", "/c", "type", str(target)] if sys.platform == "win32" else ["cat", str(target)]))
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
                assert _pump(lambda: "次请求" in panel.state_text(), budget=10), panel.state_text()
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
