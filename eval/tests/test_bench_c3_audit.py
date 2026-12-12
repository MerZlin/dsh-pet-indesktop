"""C3's settlement must agree with the logs it claims to summarize, and with itself.

The failure this file pins down actually shipped: `judgeCalls: 0` with `roles.judge.calls: 1` and
`certified: true` in the same record. The raw logs settled it — one `communicate_info_eval` call
per cell, in the task phase — so `certified` is now a computed rule (`c3_audit.certify`) and every
top-level judge field is derived from the same records the roles come from.

Every test is offline: synthetic records, no request, no reward touched.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool

LANES = pool.EVAL_ROOT / "lanes"


def load(name: str, relative: str):
    path = LANES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def audit():
    return load("tau2_c3_audit", "tau2/c3_audit.py")


def write_log(directory, name, call_name, *, call_id, prompt, completion, cached=0,
              model="deepseek/deepseek-flash"):
    directory.mkdir(parents=True, exist_ok=True)
    document = {"call_id": call_id, "call_name": call_name,
                "timestamp": "2026-11-23T13:20:00", "request": {"model": model},
                "response": {"usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                                       "prompt_tokens_details": {"cached_tokens": cached}},
                             "cost": 0.0}}
    (directory / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")


def a_cell(tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "a1", "agent_response", call_id="a1", prompt=100, completion=10)
    write_log(logs, "u1", "user_simulator_response", call_id="u1", prompt=60, completion=8)
    write_log(logs, "j1", "communicate_info_eval", call_id="j1", prompt=1161, completion=142)
    return logs, {"cell": "ds_3_zh_identity_t1", "arm": "ds", "task": "3_zh_identity",
                  "trial": 1, "reward": 1.0, "judgeCalls": 0, "judgeIds": [], "judgeUsage": []}


# ------------------------------------------------- the judge summary comes from the logs
def test_the_judge_summary_is_rebuilt_from_the_task_phase_record(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    assert settled["judgeCalls"] == 1
    assert settled["judgeIds"] == ["j1"]
    assert settled["judgeUsage"] == [{"input": 1161, "output": 142, "cached": 0}]
    assert settled["judgeCallNames"] == ["communicate_info_eval"]
    assert settled["judgePool"] == "ds"
    assert (settled["judgeTask"], settled["judgeTrial"]) == ("3_zh_identity", 1)
    assert settled["judgePhase"] == "task"


def test_the_evaluation_tap_is_recorded_as_a_fallback_not_as_the_source(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    record["judgeCalls"] = 0                     # what the eval-boundary tap observed
    settled = audit.settle(record, audit.read_cell_logs(logs))
    assert settled["evalPhaseJudgeCalls"] == 0
    assert "task-side record is the source of truth" in settled["evalPhaseNote"]
    assert settled["judgeCalls"] == 1, "the settlement is not the tap's count"


def test_the_reward_is_carried_through_untouched(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    record["reward"] = 0.0
    settled = audit.settle(record, audit.read_cell_logs(logs))
    assert settled["reward"] == 0.0


# ------------------------------- certification cannot be true while the fields say otherwise
def test_certified_and_the_roles_cannot_disagree(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    ok, reasons = audit.certify(settled)
    assert ok is True and reasons == []
    assert settled["certified"] is True
    assert (settled["roles"].get("judge") or {}).get("calls") == settled["judgeCalls"]


def test_a_record_with_zero_judge_calls_cannot_be_certified(audit, tmp_path):
    """The exact contradiction C3 shipped: judgeCalls 0 next to a certified flag."""
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    settled["judgeCalls"] = 0
    ok, reasons = audit.certify(settled)
    assert ok is False
    assert any("no judge call id" in reason or "judgeCalls" in reason for reason in reasons)


def test_an_empty_id_list_cannot_be_certified_even_with_roles_present(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    settled["judgeIds"] = []
    ok, reasons = audit.certify(settled)
    assert ok is False and any("freshness" in reason for reason in reasons)


def test_missing_judge_usage_cannot_be_certified(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    settled["judgeUsage"] = []
    ok, reasons = audit.certify(settled)
    assert ok is False and any("usage" in reason for reason in reasons)


def test_a_judge_call_without_a_task_binding_cannot_be_certified(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    settled["judgeTrial"] = None
    ok, reasons = audit.certify(settled)
    assert ok is False and any("bound" in reason for reason in reasons)


def test_a_missing_role_cannot_be_certified(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    (logs / "u1.json").unlink()
    settled = audit.settle(record, audit.read_cell_logs(logs))
    ok, reasons = audit.certify(settled)
    assert ok is False and any("simulator" in reason for reason in reasons)


def test_the_judge_count_must_match_its_distinct_ids(audit, tmp_path):
    logs, record = a_cell(tmp_path)
    settled = audit.settle(record, audit.read_cell_logs(logs))
    settled["judgeCalls"] = 3
    ok, reasons = audit.certify(settled)
    assert ok is False and any("distinct ids" in reason or "disagrees" in reason for reason in reasons)


# ---------------------------------------------------------------- reconcile over a real-ish tree
def test_reconcile_rewrites_both_artifacts_consistently(audit, tmp_path):
    root = tmp_path
    cells = root / "cells"
    logs = cells / "ds_3_zh_identity_t1" / "run" / "llm_debug"
    write_log(logs, "a1", "agent_response", call_id="a1", prompt=10, completion=1)
    write_log(logs, "u1", "user_simulator_response", call_id="u1", prompt=10, completion=1)
    write_log(logs, "j1", "communicate_info_eval", call_id="j1", prompt=20, completion=2)
    record = {"cell": "ds_3_zh_identity_t1", "arm": "ds", "task": "3_zh_identity", "trial": 1,
              "reward": 1.0, "judgeCalls": 0, "judgeIds": [], "judgeUsage": []}
    (root / "cells.json").write_text(json.dumps([record]), encoding="utf-8")
    summary = audit.reconcile(root, write=True)
    assert summary["reconciled"] == 1 and summary["certified"] == 1
    for name in ("cells.json", "cells-certified.json"):
        rows = json.loads((root / name).read_text(encoding="utf-8"))
        assert rows[0]["judgeCalls"] == 1 and rows[0]["judgeIds"] == ["j1"]
        assert rows[0]["certified"] is True
