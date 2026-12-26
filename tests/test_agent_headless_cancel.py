# -*- coding: utf-8 -*-
"""C4：headless `--agent --harness` 必须有一个**真的**取消面。

DS-START 的 C4 结论是：headless 以前没有取消面，Ctrl+C 只是把进程打断（等于 kill），
既没有 `turn.cancel`，也没有诚实的终态。红证原文：实现前发 `Ctrl+Break`，进程以
`3221225786`（`0xC000013A` = `STATUS_CONTROL_C_EXIT`）收场，一条 `turn_finished`
都没有——那正是"用 kill 冒充取消"。

每个场景由 `tests/helpers/cancel_scenario.py` 起一个**干净的控制台进程**驱动
（同一 pytest 进程连发第二次 ctrl 事件会被控制台记账吞掉；被测的仍是真实 headless
进程收到的真实 `CTRL_BREAK`）：

* `provider`：取消发生在**模型在飞**；
* `tool`：取消发生在**工具执行中**；
* `completed`：没有信号且未声明判据的完整回答，精确保留中性第五态。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HELPER = "tests.helpers.cancel_scenario"


def _run(kind: str, tmp_path: Path) -> dict:
    if sys.platform != "win32":
        pytest.skip("Ctrl+Break and APPDATA isolation require Windows")
    completed = subprocess.run(
        [sys.executable, "-m", HELPER, kind, str(tmp_path)],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=400,
        env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO)},
    )
    assert completed.returncode == 0, completed.stderr[-800:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _assert_cancelled(verdict):
    assert verdict["stopNote"], verdict["statuses"]
    assert verdict["errors"] == [], verdict["errors"]
    assert len(verdict["finished"]) == 1, verdict["kinds"]
    finished = verdict["finished"][0]
    assert finished["status"] == "stopped", finished
    assert finished["code"] == "turn_user_stopped", finished
    assert finished["exit_code"] == verdict["exit"] == 1
    assert verdict["tailAfterTerminal"] == [], verdict["tailAfterTerminal"]
    terminals = [event for event in verdict["durable"]
                 if event["category"] == "turn_terminal"]
    assert len(terminals) == 1, terminals
    terminal = terminals[0]
    payload = terminal["payload"]
    assert payload["terminalState"] == "cancelled", payload
    assert [entry["code"] for entry in payload["reasonCodes"]] == ["user_cancelled"]
    assert payload["finalizationAttempts"] == 0, payload
    assert payload["quiescence"] == {
        "cancelRequested": True, "logicalResultSettled": True,
        "executionQuiescent": True, "sideEffectUnknown": False,
    }, payload
    records = [event for event in verdict["durable"]
               if event["category"] == "cancel_resolution"]
    assert len(records) == len(verdict["records"]) == 1, records
    record = records[0]
    assert record["sequence"] > terminal["sequence"]
    assert verdict["record"]["event_id"] == record["eventId"]
    assert verdict["record"]["record"] == record["payload"]
    fields = record["payload"]
    assert fields["cancelReason"] == "user_stop", fields
    assert fields["logicalResultSettled"] is True
    assert fields["executionQuiescent"] is True
    assert fields["quiescenceAttested"] is True
    assert fields["sideEffectUnknown"] is False
    assert fields["modelCallsAfterCancel"] == 0
    assert fields["finalizationAttemptsAfterCancel"] == 0
    assert len(verdict["traces"]) == 1, verdict["traces"]
    trace = verdict["traces"][0]
    assert trace["terminalState"] == "cancelled", trace
    assert trace["cancelResolution"] == fields, trace
    return fields


def test_ctrl_break_during_the_provider_call_becomes_turn_cancel(tmp_path):
    verdict = _run("provider", tmp_path)
    assert verdict["barrier"]["type"] == "text", verdict["barrier"]
    fields = _assert_cancelled(verdict)
    assert fields["toolResolutions"] == [], fields


def test_ctrl_break_during_a_tool_call_becomes_turn_cancel(tmp_path):
    verdict = _run("tool", tmp_path)
    barrier = verdict["barrier"]
    assert barrier["category"] == "operation_transition", barrier
    assert barrier["payload"]["toState"] == "started", barrier
    fields = _assert_cancelled(verdict)
    assert len(fields["toolResolutions"]) == 1, fields["toolResolutions"]
    resolution = fields["toolResolutions"][0]
    assert resolution["operationId"] == barrier["payload"]["operationId"], resolution
    assert resolution["toolName"] == "test.sleep"
    assert resolution["outcome"] == "cancelled_quiescent"
    assert resolution["executionQuiescent"] is True
    assert resolution["sideEffectUnknown"] is False


def test_an_answer_without_any_signal_is_delivered_unverified(tmp_path):
    verdict = _run("completed", tmp_path)
    assert verdict["stopNote"] is False, verdict["statuses"]
    assert len(verdict["finished"]) == 1, verdict["kinds"]
    finished = verdict["finished"][0]
    assert finished["status"] == "delivered_unverified", finished
    # 第五终态自己的产品码（不是第四态那一格）：两者压成一个码时，headless 的
    # 脚本只能读到"同码两种终态"，终态无法从 `code` 解释（2026-12-10）。
    assert finished["code"] == "turn_delivered_without_criteria", finished
    assert finished["code"] != "turn_verification_inconclusive", finished
    assert finished["job_status"] == "delivered_unverified", finished
    assert finished["exit_code"] == verdict["exit"] == 1
    assert verdict["records"] == []
    assert verdict["errors"] == []
    assert "".join(verdict["texts"]) == "普通回答"
    assert verdict["traces"][0]["terminalState"] == "delivered_unverified"
    terminals = [event["payload"] for event in verdict["durable"]
                 if event["category"] == "turn_terminal"]
    assert len(terminals) == 1, terminals
    assert terminals[0]["terminalState"] == "delivered_unverified", terminals
    assert [entry["code"] for entry in terminals[0]["reasonCodes"]] == [
        "delivered_without_criteria"]


@pytest.mark.parametrize("category,state,name,expected", [
    ("tool_call", None, "test.sleep", False),
    ("operation_transition", "authorized", "test.sleep", False),
    ("operation_transition", "started", "other.tool", False),
    ("operation_transition", "started", "test.sleep", True),
])
def test_tool_barrier_requires_the_sleep_operations_durable_started(category, state, name, expected):
    from tests.helpers.cancel_scenario import started_sleep

    call = {"category": "tool_call", "payload": {
        "operationId": "operation:probe", "toolName": name}}
    event = {"category": category, "payload": {
        "operationId": "operation:probe", "toState": state}}
    assert (started_sleep([call, event]) is not None) is expected
