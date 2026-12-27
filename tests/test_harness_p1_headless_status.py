from __future__ import annotations

import io
import json

import pytest

from pet import agent_headless
from pet.assistant import turn_journal
from pet.chat import terminal_reason
from pet.chat.providers import ProviderError
from tests.test_agent_headless import _make_config, _ScriptedProvider


class _CallsProvider(_ScriptedProvider):
    def __init__(self, workspace, batches, *, planner_error=False):
        super().__init__(workspace)
        self.batches = iter(batches)
        self.planner_error = planner_error

    def _complete_json(self, payload, config, response_holder):
        if self.planner_error:
            raise ProviderError("isolated planner failure")
        calls = next(self.batches, [])
        return {"content": "", "tool_calls": [
            {"id": f"call-{index}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments)}}
            for index, (name, arguments) in enumerate(calls)
        ]}


def _run(tmp_path, batches, *, rounds=8, planner_error=False):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    config.data["chat_agent_tool_rounds"] = rounds
    provider = _CallsProvider(workspace, batches, planner_error=planner_error)
    events = []
    result = agent_headless.run_agent(
        "read the requested files", workspace=workspace, config=config,
        provider=provider, emit=events.append, exec_enabled=False)
    terminal = events[-1]
    assert terminal["type"] == "turn_finished"
    assert (terminal["status"], terminal["code"], terminal["exit_code"]) == (
        result.status, result.code, result.exit_code)
    return result


def test_unresolved_real_tool_failure_is_not_task_success(tmp_path):
    result = _run(tmp_path, [[("fs_read", {"path": "missing.txt"})]])
    assert result.trace["terminal"] == "completed"
    assert result.trace["calls"][0]["ok"] is False
    assert (result.status, result.exit_code) == ("failed", 1)
    assert result.code


def test_other_tool_success_does_not_resolve_failure(tmp_path):
    result = _run(tmp_path, [
        [("fs_read", {"path": "missing.txt"})],
        [("fs_write", {"path": "other.txt", "content": "ok"})],
    ])
    assert [call["ok"] for call in result.trace["calls"]] == [False, True]
    assert (result.status, result.exit_code) == ("failed", 1)


def test_same_tool_explicit_retry_success_resolves_failure(tmp_path):
    result = _run(tmp_path, [
        [("fs_read", {"path": "retry.txt"})],
        [("fs_write", {"path": "retry.txt", "content": "ready"})],
        [("fs_read", {"path": "retry.txt"})],
    ])
    assert [call["ok"] for call in result.trace["calls"]] == [False, True, True]
    assert (result.status, result.exit_code) == ("completed", 0)


def test_later_failure_reopens_same_tool_failure(tmp_path):
    result = _run(tmp_path, [
        [("fs_write", {"path": "ready.txt", "content": "ready"})],
        [("fs_read", {"path": "ready.txt"})],
        [("fs_read", {"path": "missing.txt"})],
    ])
    assert (result.status, result.exit_code) == ("failed", 1)


@pytest.mark.parametrize("planner_error,rounds,expected", [
    (True, 8, terminal_reason.REASON_PLANNER_DEGRADED),
    (False, 1, terminal_reason.REASON_ROUNDS_EXHAUSTED),
])
def test_generation_budget_or_degradation_is_not_success(
        tmp_path, planner_error, rounds, expected):
    result = _run(tmp_path, [[("fs_write", {"path": "ok.txt", "content": "ok"})]],
                  planner_error=planner_error, rounds=rounds)
    assert result.trace["generation_code"] == expected
    assert (result.status, result.code, result.exit_code) == ("failed", expected, 1)


class _TextOnlyProvider:
    def stream(self, messages, config, cancel_event):
        yield "text without terminal evidence"


def test_text_without_terminal_evidence_fails_in_jsonl_main(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    out = io.StringIO()
    code = agent_headless.main(
        ["--agent", "x", "--json", "--workspace", str(workspace)],
        config=config, provider=_TextOnlyProvider(), stdout=out)
    terminal = json.loads(out.getvalue().splitlines()[-1])
    assert (code, terminal["status"], terminal["exit_code"]) == (1, "failed", 1)
    assert terminal["code"]


def _fold(calls=(), **changes):
    return turn_journal.TurnFold(
        generation_terminal="completed", tool_calls=tuple(calls), **changes)


def _status(folded):
    return agent_headless._turn_status(
        folded, had_text=True, failed=False, cancelled=False)


@pytest.mark.parametrize("changes", [
    {"omitted_calls": 1, "failed_tools": 1},
    {"omitted_open_calls": 1}, {"open_calls": ("open",)},
    {"incomplete": True}, {"degraded": True}, {"coverage_incomplete": True},
    {"workspace_changed": True}, {"write_failures": 1},
])
def test_incomplete_or_unknown_evidence_is_never_success(changes):
    assert _status(_fold(**changes))[0] == "failed"


@pytest.mark.parametrize("code", sorted(terminal_reason.GENERATION_CODES
                                       | terminal_reason.RECOVERY_CODES))
def test_all_budget_and_degradation_codes_are_nonzero(code):
    assert _status(_fold(generation_code=code)) == ("failed", code)


def test_missing_fold_is_not_success():
    assert _status(None)[0] == "failed"


def test_failure_outside_retained_details_cannot_be_recovered():
    assert _status(_fold(failed_tools=1, completed_tools=24, omitted_calls=1))[0] == "failed"


def test_real_tool_detail_overflow_with_exact_success_totals_can_complete(tmp_path):
    calls = [("fs_write", {"path": f"{index}.txt", "content": "ok"})
             for index in range(turn_journal.MAX_TRACKED_CALLS + 1)]
    result = _run(tmp_path, [calls[index:index + 4] for index in range(0, len(calls), 4)])
    assert result.trace["terminal"] == "completed"
    assert len(result.trace["calls"]) == turn_journal.MAX_TRACKED_CALLS
    assert (result.status, result.exit_code) == ("completed", 0)


def test_each_failing_tool_requires_its_own_recovery(tmp_path):
    result = _run(tmp_path, [
        [("fs_read", {"path": "missing.txt"}), ("fs_write", {})],
        [("fs_write", {"path": "ok.txt", "content": "ok"})],
    ])
    assert [call["ok"] for call in result.trace["calls"]] == [False, False, True]
    assert (result.status, result.exit_code) == ("failed", 1)


def test_completed_generation_without_text_is_not_task_success():
    assert agent_headless._turn_status(
        _fold(), had_text=False, failed=False, cancelled=False) == ("failed", "empty_answer")


@pytest.mark.parametrize("code", ["no_surface", "denied_by_user", "exec_denied_policy",
                                  "tool_timeout", "failed"])
def test_same_tool_without_operation_identity_cannot_resolve_failure(code):
    calls = [
        {"tool": "exec_run", "state": "result", "ok": False, "code": code},
        {"tool": "exec_run", "state": "result", "ok": True, "code": "ok"},
    ]
    assert _status(_fold(calls, failed_tools=1, completed_tools=1))[0] == "failed"
