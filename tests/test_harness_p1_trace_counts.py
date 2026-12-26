from __future__ import annotations

import json

import pytest

from pet.assistant import turn_journal as journal
from pet.assistant import turn_trace
from pet.config import Config


def _journal(tmp_path, count, *, failure_at=None, open_count=0):
    config = Config(base=tmp_path / "config-base")
    writer = journal.TurnJournal(config, session_id="trace-session", turn_id="trace-turn")
    writer.note_turn_started()
    for number in range(1, count + 1):
        invocation = f"call-{number}"
        writer.note_tool_started(invocation, "fs_read")
        ok = number != failure_at
        writer.note_tool_result(invocation, "fs_read", ok, code="ok" if ok else "failed")
    for number in range(open_count):
        writer.note_tool_started(f"open-{number}", "fs_read")
    writer.note_generation_terminal("completed")
    assert writer.healthy
    return config


@pytest.mark.parametrize("count", [25, 40, 60])
def test_omitted_failure_keeps_exact_fold_totals_and_explicit_detail_gap(tmp_path, count):
    config = _journal(tmp_path, count, failure_at=40 if count == 40 else 25)
    folded = journal.load_turn(config, "trace-session", "trace-turn")
    assert (folded.completed_tools, folded.failed_tools, folded.unknown_tools) == (count - 1, 1, 0)
    displayed = len(folded.tool_calls)
    assert displayed in (24, 25)
    assert folded.omitted_calls > 0
    assert all(entry["ok"] for entry in folded.tool_calls)
    assert not folded.coverage_incomplete

    trace = turn_trace.export_turn(config, "trace-session", "trace-turn", audit_rows=[])

    assert trace.get("totals") == {
        "calls": count, "completed_tools": count - 1, "failed_tools": 1, "unknown": 0,
    }, trace
    assert trace["omitted_calls"] == folded.omitted_calls
    assert trace["details_complete"] is False
    assert trace["incomplete"] is False
    assert trace["schema"] == "pet.turn_trace/1"
    assert len(trace["calls"]) == trace["counts"]["calls"] == displayed
    assert trace["counts"]["known"] == displayed
    assert trace["counts"]["unknown"] == 0
    assert all(call["ok"] for call in trace["calls"])
    assert sum(trace["counts"]["duration"].values()) == displayed


@pytest.mark.parametrize("count", [25, 40, 60])
def test_open_call_beyond_display_is_counted_once(tmp_path, count):
    config = _journal(tmp_path, count, failure_at=25, open_count=1)
    folded = journal.load_turn(config, "trace-session", "trace-turn")
    trace = turn_trace.export_turn(config, "trace-session", "trace-turn", audit_rows=[])

    assert trace.get("totals") == {
        "calls": count + 1, "completed_tools": count - 1, "failed_tools": 1, "unknown": 1,
    }, trace
    assert trace["totals"]["unknown"] == folded.unknown_tools
    assert trace["omitted_calls"] == folded.omitted_calls
    assert trace["details_complete"] is False
    assert trace["counts"]["unknown"] == 1
    assert trace["calls"][-1]["ok"] is None
    assert trace["calls"][-1]["unknown"] is True


@pytest.mark.parametrize("count", [25, 40, 60])
def test_untracked_open_calls_keep_unknown_lower_bound_and_incompleteness(tmp_path, count):
    config = _journal(tmp_path, 0, open_count=count)
    folded = journal.load_turn(config, "trace-session", "trace-turn")
    trace = turn_trace.export_turn(config, "trace-session", "trace-turn", audit_rows=[])

    assert trace.get("totals") == {
        "calls": count, "completed_tools": 0, "failed_tools": 0, "unknown": count,
    }, trace
    assert trace["totals"]["unknown"] == folded.unknown_tools
    assert trace["counts"]["unknown"] == 24
    assert trace["counts"]["omitted_unknown"] == count - 24
    assert trace["omitted_calls"] == count - 24
    assert trace["details_complete"] is False
    assert trace["incomplete"] is True


@pytest.mark.parametrize("count", [0, 1, 24])
def test_complete_detail_boundary_and_empty_journal(tmp_path, count):
    config = _journal(tmp_path, count)
    trace = turn_trace.export_turn(config, "trace-session", "trace-turn", audit_rows=[])

    assert trace.get("totals") == {
        "calls": count, "completed_tools": count, "failed_tools": 0, "unknown": 0,
    }, trace
    assert trace["omitted_calls"] == 0
    assert trace["details_complete"] is True
    assert len(trace["calls"]) == count


def test_cli_long_trace_exports_totals_without_changing_journal(tmp_path, capsys):
    config = _journal(tmp_path, 60, failure_at=25)
    path = journal.journal_path(config, "trace-session", "trace-turn")
    before = path.read_bytes()

    result = turn_trace.main([
        "--base", str(tmp_path / "config-base"), "--session", "trace-session",
        "--turn", "trace-turn", "--json",
    ])

    assert result == 0
    trace = json.loads(capsys.readouterr().out)
    assert trace.get("totals", {}).get("failed_tools") == 1, trace
    assert trace["totals"]["calls"] == 60
    assert trace["details_complete"] is False
    assert path.read_bytes() == before
    assert str(tmp_path) not in json.dumps(trace)
