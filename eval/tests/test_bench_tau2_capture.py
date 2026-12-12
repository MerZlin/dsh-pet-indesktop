"""τ² role attribution: from the harness's own call tags, and fail closed.

Astra's gate was that usage must be certified per role, not inferred from message order. τ²
tags every LLM call with `call_name` and can dump one JSON per call; these tests hold the
mapping rules, the fail-closed behaviour, the same-key aggregation and the "usage missing is an
infrastructure failure, not a zero-token success" rule — all against synthetic logs, so no
request is needed to check the capture itself.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool

LANES = pool.EVAL_ROOT / "lanes"


def load_capture():
    path = LANES / "tau2" / "capture_usage.py"
    spec = importlib.util.spec_from_file_location("tau2_capture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def capture():
    return load_capture()


def manifest():
    return json.loads((LANES / "tau2" / "bench.json").read_text(encoding="utf-8"))


def write_log(directory, name, call_name, usage, model="deepseek/deepseek-flash", call_id=None):
    directory.mkdir(parents=True, exist_ok=True)
    document = {"call_id": call_id or name[:8], "call_name": call_name,
                "timestamp": "2026-11-23T00:00:00", "request": {"model": model},
                "response": {"usage": usage, "cost": 0.0}}
    (directory / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")


def test_the_three_roles_come_from_the_harness_tags(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "a1", "agent_response", {"prompt_tokens": 100, "completion_tokens": 10})
    write_log(logs, "u1", "user_simulator_response", {"prompt_tokens": 60, "completion_tokens": 8})
    write_log(logs, "j1", "llm_judge_review", {"prompt_tokens": 200, "completion_tokens": 4,
                                               "prompt_tokens_details": {"cached_tokens": 50}})
    records = capture.read_logs(logs)
    entries, problems = capture.ledger_entries(records, manifest(),
                                               cell="tau2-text-v1::0_zh_identity")
    assert problems == []
    by_role = {entry["role"]: entry for entry in entries}
    assert set(by_role) == {"agent", "simulator", "judge"}
    assert by_role["agent"]["tokens"] == {"input": 100, "output": 10, "cached": 0}
    assert by_role["judge"]["tokens"]["cached"] == 50
    assert all(entry["pool"] == "ds" for entry in entries), "one key, three roles, one pool"
    assert all(entry["requestId"] for entry in entries)


def test_same_key_roles_aggregate_into_one_pool_but_stay_separate_roles(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    for index, (name, call) in enumerate((("a1", "agent_response"),
                                          ("u1", "user_simulator_response"),
                                          ("j1", "communicate_judge_eval"))):
        write_log(logs, name, call, {"prompt_tokens": 10, "completion_tokens": 1})
    records = capture.read_logs(logs)
    entries, problems = capture.ledger_entries(records, manifest(), cell="c")
    assert problems == []
    totals = capture.summary(records, entries)
    assert totals["totalTokens"] == 33
    assert set(totals["perRole"]) == {"agent", "simulator", "judge"}
    assert all(bucket["pools"] == ["ds"] for bucket in totals["perRole"].values())


def test_an_unknown_call_tag_fails_closed(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "x1", "some_new_internal_call", {"prompt_tokens": 5, "completion_tokens": 1})
    records = capture.read_logs(logs)
    entries, problems = capture.ledger_entries(records, manifest(), cell="c")
    assert entries == []
    assert any("not a recognised role tag" in problem for problem in problems)
    assert capture.main(["--log-dir", str(logs), "--json"]) == 1, (
        "an unattributable call must not certify")


def test_a_missing_role_fails_closed(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "a1", "agent_response", {"prompt_tokens": 10, "completion_tokens": 1})
    write_log(logs, "u1", "user_simulator_response", {"prompt_tokens": 10, "completion_tokens": 1})
    records = capture.read_logs(logs)
    _entries, problems = capture.ledger_entries(records, manifest(), cell="c")
    assert any("judge" in problem and "cannot be certified" in problem for problem in problems)


def test_usage_missing_is_an_infrastructure_failure_not_a_zero(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "a1", "agent_response", {})
    records = capture.read_logs(logs)
    entries, _problems = capture.ledger_entries(records, manifest(), cell="c")
    assert entries[0]["status"] == "infra-failed"
    assert entries[0]["tokens"] == {"input": 0, "output": 0, "cached": 0}
    summary = capture.summary(records, entries)
    assert summary["perRole"]["agent"]["missingUsage"] == 1


def test_a_model_without_a_pool_is_refused(capture, tmp_path):
    logs = tmp_path / "llm_debug"
    write_log(logs, "a1", "agent_response", {"prompt_tokens": 1, "completion_tokens": 1},
              model="mystery/model")
    records = capture.read_logs(logs)
    _entries, problems = capture.ledger_entries(records, manifest(), cell="c")
    assert any("no declared pool" in problem for problem in problems)


def test_a_missing_log_directory_is_exit_two(capture, tmp_path, capsys):
    assert capture.main(["--log-dir", str(tmp_path / "nope")]) == 2
    assert "verbose-logs" in capsys.readouterr().err


# ----------------------------------- the judge, captured at the evaluation boundary
def load_judge():
    import importlib.util
    path = LANES / "tau2" / "capture_judge.py"
    spec = importlib.util.spec_from_file_location("tau2_judge", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeUsage:
    def __init__(self, prompt, completion, cached):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.prompt_tokens_details = type("D", (), {"cached_tokens": cached})()


class FakeResponse:
    def __init__(self, model, usage, response_id):
        self.model = model
        self.usage = usage
        self.id = response_id


def test_the_judge_tap_attributes_by_process_boundary(capture, tmp_path):
    """During a rescore only the judge runs, so a completion in this process is the judge."""
    judge = load_judge()
    tap = judge.JudgeTap(manifest(), "cell")
    started = __import__("datetime").datetime(2026, 11, 23, 9, 0, 0)
    ended = __import__("datetime").datetime(2026, 11, 23, 9, 0, 1, 500000)
    tap.log_success_event({"model": "deepseek/deepseek-flash"},
                          FakeResponse("deepseek/deepseek-flash",
                                       FakeUsage(1800, 42, 900), "req_judge_1"),
                          started, ended)
    assert len(tap.entries) == 1
    entry = tap.entries[0]
    assert entry["role"] == "judge" and entry["pool"] == "ds"
    assert entry["tokens"] == {"input": 1800, "output": 42, "cached": 900}
    assert entry["requestId"] == "req_judge_1"
    assert entry["latencySeconds"] == 1.5 and entry["status"] == "scored"
    assert tap.unattributed == []


def test_a_judge_call_without_a_declared_pool_is_unattributed(capture):
    judge = load_judge()
    tap = judge.JudgeTap(manifest(), "cell")
    tap.log_success_event({"model": "mystery/model"},
                          FakeResponse("mystery/model", FakeUsage(10, 1, 0), "r"), None, None)
    assert tap.unattributed and tap.entries[0]["status"] == "infra-failed"


def test_a_failed_judge_call_is_recorded_with_zero_tokens(capture):
    judge = load_judge()
    tap = judge.JudgeTap(manifest(), "cell")
    tap.log_failure_event({"model": "deepseek/deepseek-flash", "litellm_call_id": "r2"},
                          None, None, None)
    entry = tap.entries[0]
    assert entry["status"] == "infra-failed" and entry["tokens"] == {
        "input": 0, "output": 0, "cached": 0}
    assert entry["pool"] == "ds" and entry["requestId"] == "r2"


def test_the_tap_keeps_no_prompt_or_answer(capture):
    judge = load_judge()
    tap = judge.JudgeTap(manifest(), "cell")
    tap.log_success_event({"model": "deepseek/deepseek-flash",
                           "messages": [{"role": "user", "content": "SECRET PROMPT TEXT"}]},
                          FakeResponse("deepseek/deepseek-flash", FakeUsage(5, 1, 0), "r"),
                          None, None)
    blob = json.dumps(tap.entries)
    assert "SECRET PROMPT TEXT" not in blob
    assert set(tap.entries[0]) == {"cell", "role", "model", "pool", "requestId", "tokens",
                                   "latencySeconds", "status", "phase", "source"}
