# -*- coding: utf-8 -*-
"""只读回合轨迹导出：空流水、未闭合、耗时桶与脱敏。

这些用例只读 journal（以及可选的现有审计行）——不写 journal schema、不改任何提示。
"""

from __future__ import annotations

import json

from pet.assistant import turn_journal as journal
from pet.assistant import turn_trace
from pet.assistant.namespace import ASSISTANT_NAMESPACE
from pet.config import Config


def _config(tmp_path):
    return Config(base=tmp_path / "config-base")


def _write_audit(config, rows):
    path = config.dir / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


def test_empty_journal_returns_an_empty_trace_without_raising(tmp_path):
    config = _config(tmp_path)

    trace = turn_trace.export_turn(config, "session-missing", "turn-missing")

    assert trace["calls"] == []
    assert trace["journal_state"] == "missing"
    assert trace["terminal"] == "unknown"
    assert trace["counts"]["calls"] == 0
    assert trace["counts"]["unknown"] == 0
    assert trace.get("totals") == {
        "calls": 0, "completed_tools": 0, "failed_tools": 0, "unknown": 0,
    }
    assert trace["omitted_calls"] == 0
    assert trace["details_complete"] is True
    assert turn_trace.trace_from_fold(None)["totals"] == trace["totals"]
    json.dumps(trace, ensure_ascii=False)


def test_closed_calls_keep_sequence_tool_code_and_duration_buckets(tmp_path):
    config = _config(tmp_path)
    writer = journal.TurnJournal(
        config,
        session_id="session-1",
        turn_id="turn-1",
        character_id=ASSISTANT_NAMESPACE,
    )
    writer.note_turn_started()
    writer.note_tool_started("r0c0", "fs_read")
    writer.note_tool_result("r0c0", "fs_read", True, code="ok")
    writer.note_tool_started("r0c1", "fs_write")
    writer.note_tool_result("r0c1", "fs_write", False, code="no_surface")
    writer.note_generation_terminal("completed")
    audit = _write_audit(config, [
        {"turn": "turn-1", "session": "session-1", "tool": "fs_read",
         "ok": True, "code": "ok", "duration_ms": 12.0},
        {"turn": "turn-1", "session": "session-1", "tool": "fs_write",
         "ok": False, "code": "no_surface", "duration_ms": 2_500.0},
    ])

    trace = turn_trace.export_turn(config, "session-1", "turn-1", audit_path=audit)

    assert trace["terminal"] == "completed"
    assert [call["seq"] for call in trace["calls"]] == [1, 2]
    assert [call["tool"] for call in trace["calls"]] == ["fs_read", "fs_write"]
    assert [call["code"] for call in trace["calls"]] == ["ok", "no_surface"]
    assert [call["unknown"] for call in trace["calls"]] == [False, False]
    assert [call["duration_bucket"] for call in trace["calls"]] == ["fast", "medium"]
    assert trace["counts"]["known"] == 2
    assert trace["counts"]["unknown"] == 0
    assert str(config.dir) not in json.dumps(trace, ensure_ascii=False)


def test_unclosed_tool_call_is_unknown_never_guessed(tmp_path):
    config = _config(tmp_path)
    writer = journal.TurnJournal(
        config,
        session_id="session-2",
        turn_id="turn-2",
        character_id=ASSISTANT_NAMESPACE,
    )
    writer.note_turn_started()
    writer.note_tool_started("r0c0", "fs_write")
    writer.note_generation_terminal("failed")

    trace = turn_trace.export_turn(config, "session-2", "turn-2")

    assert trace["calls"] == [{
        "seq": 1,
        "tool": "fs_write",
        "code": "unknown",
        "ok": None,
        "state": "unknown",
        "unknown": True,
        "duration_bucket": "unknown",
    }]
    assert trace["counts"]["unknown"] == 1
    assert trace["counts"]["known"] == 0
    assert trace["terminal"] == "failed"


def test_paths_and_credential_like_labels_are_redacted(tmp_path):
    folded = journal.TurnFold(
        turn_id="turn-secret",
        session_id="session-secret",
        started=True,
        generation_terminal="failed",
        tool_calls=(
            {
                "call_id": "c1",
                "invocation_id": "c1",
                "provider_call_id": "",
                "tool": "C:/Users/me/private/secret.txt",
                "state": "started",
                "ok": False,
                "code": "",
            },
            {
                "call_id": "c2",
                "invocation_id": "c2",
                "provider_call_id": "",
                "tool": "sk-live-not-a-real-key",
                "state": "result",
                "ok": False,
                "code": "token=not-a-real-token",
            },
        ),
        open_calls=("c1",),
    )

    trace = turn_trace.trace_from_fold(folded)
    text = json.dumps(trace, ensure_ascii=False)

    assert "C:/Users" not in text
    assert "sk-live" not in text
    assert "token=not-a-real-token" not in text
    assert [call["tool"] for call in trace["calls"]] == ["redacted", "redacted"]
    assert [call["code"] for call in trace["calls"]] == ["unknown", "redacted"]


def test_optional_inline_duration_and_unknown_bucket(tmp_path):
    config = _config(tmp_path)
    writer = journal.TurnJournal(
        config,
        session_id="session-3",
        turn_id="turn-3",
        character_id=ASSISTANT_NAMESPACE,
    )
    writer.note_turn_started()
    writer.note_tool_started("r0c0", "fs_read")
    writer.note_tool_result("r0c0", "fs_read", True, code="ok")
    # 不写审计行：没有耗时证据时必须如实报 unknown，不能编一个桶。
    trace = turn_trace.export_turn(config, "session-3", "turn-3")
    assert trace["calls"][0]["duration_bucket"] == "unknown"
