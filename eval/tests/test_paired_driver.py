"""The paired driver transcribes a run; it never invents one.

`eval/paired.py` reads exactly two files out of an arm, and both of them can be faked by a
driver that rounds up: an attempt count taken from the system's own summary, or a cost of
`0` for tokens nobody measured. These tests fix in place that this driver does neither.

What is checked, one group each:

* the attempt ledger has one line per arrival the **tap** saw, and the product's own
  `modelCalls` does not get to outvote it (`test_one_line_per_attempt_*`,
  `test_the_attempt_count_is_the_taps_*`);
* a scripted endpoint records its request count and leaves the token fields `null` with a
  reason — never `0` (`test_a_scripted_run_*`);
* a proxied endpoint sums the usage objects it observed, and a run whose attempts only
  partly reported usage is `unknown` with the floor kept aside, not a total
  (`test_a_proxied_run_*`, `test_a_partial_usage_*`);
* a usage object in a spelling this driver does not know is `unknown`, not a guess
  (`test_an_unknown_usage_spelling_*`);
* a launch that never happened writes no attempts file at all, so `paired` calls it
  `infra`; a run that started and made no request writes an empty one, so `paired` counts
  `0` — the two are different facts and they are recorded differently
  (`test_a_run_that_never_started_*`, `test_a_started_run_with_no_request_*`);
* the ledgers never copy the prompt body (`test_the_ledgers_never_copy_the_prompt`).

Every fixture here is a fake tap and a fake launch: no `pet-harness` build, no socket, no
credential. What is under test is the transcription, and a test that needed a real model to
check "was the token field null" would be untestable on the day it mattered.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from eval import pool

LANE = pool.EVAL_ROOT / "lanes" / "paired"
if str(LANE) not in sys.path:
    sys.path.insert(0, str(LANE))

import run_arm

SCRIPTED_PROFILE = pool.EVAL_ROOT / "profiles" / "local-scripted.json"

PROMPT_MARKER = "PROMPT-MARKER-MUST-NOT-BE-COPIED"


# --------------------------------------------------------------------------- fixtures
class _FakeTap:
    """The tap's face as the driver uses it: arrivals, model probes, start/stop."""

    def __init__(self, rows=(), *, models_rows=(), facts=None) -> None:
        self.rows = list(rows)
        self.models_rows = list(models_rows)
        self._facts = facts or {"chatRequests": len(self.rows)}
        self.started = 0
        self.stopped = 0

    def start(self) -> str:
        self.started += 1
        return "http://127.0.0.1:9/v1"

    def stop(self) -> None:
        self.stopped += 1

    def chat_requests(self) -> list:
        return list(self.rows)

    def facts(self) -> dict:
        return dict(self._facts)


def chat_row(index: int, **extra) -> dict:
    """One arrival as the real tap records it, prompt body included on purpose."""
    row = {"n": index, "method": "POST", "path": "/v1/chat/completions",
           "receivedAt": 1_700_000_000.5 + index, "sawAuthorization": True,
           "body": {"messages": [{"role": "user", "content": PROMPT_MARKER}]}}
    row.update(extra)
    return row


def launch_that(tap, *, rows=(), started: bool = True, summary=None, exit_code: int = 0):
    """A fake `pet-harness`: it "runs" (the tap sees the arrivals) and then exits."""
    stdout = json.dumps(summary) if summary is not None else ""

    def _launch(argv, *, cwd, env, timeout_seconds):
        if not started:
            return {"argv": [str(item) for item in argv], "exitCode": None,
                    "timedOut": False, "started": False,
                    "error": "the binary is absent", "seconds": 0.0,
                    "stdout": "", "stderr": "no such file"}
        for row in rows:
            tap.rows.append(dict(row))
        return {"argv": [str(item) for item in argv], "exitCode": exit_code,
                "timedOut": False, "started": True, "error": None, "seconds": 0.1,
                "stdout": stdout, "stderr": ""}

    return _launch


def scripted_args(tmp_path, *, task="say hello", ceiling=4, wall_clock_ms=30_000):
    turns = tmp_path / "turns.json"
    turns.write_text(json.dumps([{"text": "hello"}]), encoding="utf-8")
    return run_arm.build_parser().parse_args([
        "--artifact", str(tmp_path / "artifact"),
        "--home", str(tmp_path / "home"),
        "--work", str(tmp_path / "work"),
        "--profile", str(SCRIPTED_PROFILE),
        "--script", str(turns),
        "--task", task,
        "--attempt-ceiling", str(ceiling),
        "--wall-clock-ms", str(wall_clock_ms),
        "--chain", "c1", "--system", "candidate", "--repeat", "1",
        "--harness", str(tmp_path / "pet-harness"),
    ])


def proxy_profile(tmp_path) -> Path:
    """A profile whose endpoint is a real one behind the tap (never contacted here)."""
    document = {
        "profileId": "paired-proxy",
        "provider": "openai",
        "model": "paired-proxy-model",
        "endpointMode": "proxy",
        "baseUrl": "https://upstream.invalid/v1",
        "credentialEnv": "PET_PAIRED_TEST_KEY",
        "contextWindow": 131072,
        "maxOutputTokens": 8192,
        "capabilities": {"toolCalling": True},
    }
    path = tmp_path / "proxy-profile.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def proxy_args(tmp_path, *, profile=None):
    args = scripted_args(tmp_path)
    args.profile = str(profile or proxy_profile(tmp_path))
    return args


@pytest.fixture
def proxy_key(monkeypatch):
    """The operator's exported credential: a value, so the refusal below does not fire."""
    monkeypatch.setenv("PET_PAIRED_TEST_KEY", "placeholder-credential-not-real")
    return "placeholder-credential-not-real"


def read_attempts(artifact) -> list:
    path = Path(artifact) / run_arm.ATTEMPTS_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def read_usage(artifact) -> dict:
    return json.loads((Path(artifact) / run_arm.USAGE_FILE).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- attempts
def test_one_line_per_attempt_the_tap_saw(tmp_path) -> None:
    """Three arrivals, three lines, in arrival order, with the ordinal written down."""
    tap = _FakeTap()
    rows = [chat_row(1), chat_row(2), chat_row(3)]
    args = scripted_args(tmp_path)

    result = run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    ledger = read_attempts(tmp_path / "artifact")
    assert [entry["attempt"] for entry in ledger] == [1, 2, 3]
    assert [entry["path"] for entry in ledger] == ["/v1/chat/completions"] * 3
    assert all(entry["method"] == "POST" for entry in ledger)
    assert all(entry["sawAuthorization"] is True for entry in ledger)
    assert result["ledgers"]["attempts"]["lines"] == 3
    assert tap.started == 1 and tap.stopped == 1, "the endpoint is started and stopped"


def test_the_attempt_count_is_the_taps_not_the_products(tmp_path) -> None:
    """The system's own `modelCalls` never outvotes the arrivals: 3 on the wire, 1 claimed."""
    tap = _FakeTap()
    rows = [chat_row(1), chat_row(2), chat_row(3)]
    args = scripted_args(tmp_path)

    run_arm.execute(args, tap=tap,
                    launch=launch_that(tap, rows=rows, summary={"modelCalls": 1}))

    assert read_usage(tmp_path / "artifact")["requests"] == 3
    assert len(read_attempts(tmp_path / "artifact")) == 3


def test_attempt_fields_the_tap_did_not_observe_are_absent(tmp_path) -> None:
    """A scripted arrival has no status; the line says nothing instead of inventing one."""
    tap = _FakeTap()
    args = scripted_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=[chat_row(1)]))

    entry = read_attempts(tmp_path / "artifact")[0]
    assert "status" not in entry
    assert "aborted" not in entry
    assert "usageObserved" not in entry


def test_a_proxied_arrival_keeps_its_status_and_usage_marks(tmp_path, proxy_key) -> None:
    """A proxied arrival carries what the relay saw: the status and whether usage came back."""
    tap = _FakeTap()
    row = chat_row(1, status=429, aborted=False, usage={"prompt_tokens": 3,
                                                        "completion_tokens": 4})
    args = proxy_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=[row]))

    entry = read_attempts(tmp_path / "artifact")[0]
    assert entry["status"] == 429
    assert entry["aborted"] is False
    assert entry["usageObserved"] is True


# --------------------------------------------------------------------------- usage
def test_a_scripted_run_records_requests_and_leaves_tokens_unknown(tmp_path) -> None:
    """A scripted endpoint metered nothing: requests are measured, tokens are `null` + why."""
    tap = _FakeTap()
    rows = [chat_row(1), chat_row(2)]
    args = scripted_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    usage = read_usage(tmp_path / "artifact")
    assert usage["requests"] == 2
    assert usage["mode"] == run_arm.SCRIPTED
    assert usage["inputTokens"] is None and usage["outputTokens"] is None
    assert usage["inputTokens"] != 0 and usage["outputTokens"] != 0, "unknown is never 0"
    assert isinstance(usage["unknown"], dict)
    assert set(usage["unknown"]["fields"]) == {"inputTokens", "outputTokens"}
    assert "scripted" in usage["unknown"]["reason"]


def test_a_proxied_run_sums_the_usage_objects_it_observed(tmp_path, proxy_key) -> None:
    """Two metered attempts: the tokens are the sum of what the endpoint itself reported."""
    tap = _FakeTap()
    rows = [
        chat_row(1, status=200, usage={"prompt_tokens": 100, "completion_tokens": 20}),
        chat_row(2, status=200, usage={"prompt_tokens": 150, "completion_tokens": 30}),
    ]
    args = proxy_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    usage = read_usage(tmp_path / "artifact")
    assert usage["requests"] == 2
    assert usage["inputTokens"] == 250
    assert usage["outputTokens"] == 50
    assert usage["unknown"] is None
    assert usage["source"] == "upstream-usage-object"


def test_a_partial_usage_is_unknown_not_a_lower_sum(tmp_path, proxy_key) -> None:
    """Two of three attempts metered: a floor is kept aside, the tokens stay `null`."""
    tap = _FakeTap()
    rows = [
        chat_row(1, status=200, usage={"prompt_tokens": 100, "completion_tokens": 20}),
        chat_row(2, status=200, usage={"prompt_tokens": 50, "completion_tokens": 10}),
        chat_row(3, status=500),
    ]
    args = proxy_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    usage = read_usage(tmp_path / "artifact")
    assert usage["requests"] == 3
    assert usage["inputTokens"] is None and usage["outputTokens"] is None
    assert usage["inputTokens"] != 0
    assert "2 of 3" in usage["unknown"]["reason"]
    floor = usage["partial"]
    assert (floor["inputTokens"], floor["outputTokens"]) == (150, 30)
    assert (floor["attemptsWithUsage"], floor["attempts"]) == (2, 3)


def test_an_unknown_usage_spelling_is_unknown_not_a_guess(tmp_path, proxy_key) -> None:
    """A usage object in a spelling this driver does not know is not read by field position."""
    tap = _FakeTap()
    rows = [chat_row(1, status=200, usage={"weirdInput": 5, "weirdOutput": 6})]
    args = proxy_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    usage = read_usage(tmp_path / "artifact")
    assert usage["inputTokens"] is None and usage["outputTokens"] is None
    assert "usage object" in usage["unknown"]["reason"]


def test_the_anthropic_spelling_is_read(tmp_path, proxy_key) -> None:
    """`input_tokens`/`output_tokens` is a usage object too, and it is summed like any other."""
    tap = _FakeTap()
    rows = [chat_row(1, status=200, usage={"input_tokens": 7, "output_tokens": 3})]
    args = proxy_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=rows))

    usage = read_usage(tmp_path / "artifact")
    assert (usage["inputTokens"], usage["outputTokens"]) == (7, 3)
    assert usage["unknown"] is None


# --------------------------------------------------------------------------- refusals
def test_a_run_that_never_started_writes_no_attempt_ledger(tmp_path) -> None:
    """No launch, no ledger: `paired` reads an absent file as `infra`, which is the truth."""
    tap = _FakeTap()
    args = scripted_args(tmp_path)

    result = run_arm.execute(args, tap=tap,
                             launch=launch_that(tap, started=False))

    artifact = tmp_path / "artifact"
    assert not (artifact / run_arm.ATTEMPTS_FILE).exists()
    assert not (artifact / run_arm.USAGE_FILE).exists()
    assert result["ledgers"]["attempts"] is None
    record = json.loads((artifact / run_arm.RUN_FILE).read_text(encoding="utf-8"))
    assert record["started"] is False
    assert "absent" in (record["error"] or "")


def test_a_started_run_with_no_request_is_zero_lines_not_a_missing_file(tmp_path) -> None:
    """A run that started and spent nothing is `0` attempts — a measurement, not an absence."""
    tap = _FakeTap()
    args = scripted_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=[]))

    artifact = tmp_path / "artifact"
    assert (artifact / run_arm.ATTEMPTS_FILE).is_file()
    assert read_attempts(artifact) == []
    usage = read_usage(artifact)
    assert usage["requests"] == 0
    assert usage["inputTokens"] is None, "no request is still no measured tokens"


def test_a_scripted_arm_without_a_script_is_refused(tmp_path) -> None:
    """The endpoint answers from the script; a scripted arm with none would measure nothing."""
    args = scripted_args(tmp_path)
    args.script = None
    with pytest.raises(run_arm.DriverError):
        run_arm.execute(args, tap=_FakeTap(), launch=launch_that(_FakeTap()))


def test_a_proxied_arm_without_its_credential_is_refused(tmp_path, monkeypatch) -> None:
    """No key in the environment is a refusal here, not a 401 in the middle of a run."""
    monkeypatch.delenv("PET_PAIRED_TEST_KEY", raising=False)
    args = proxy_args(tmp_path)
    with pytest.raises(run_arm.DriverError):
        run_arm.execute(args, tap=_FakeTap(), launch=launch_that(_FakeTap()))


def test_an_arm_without_a_budget_is_refused(tmp_path) -> None:
    """No ceiling, no run: an arm with no budget is an unbounded spend, not a default."""
    args = scripted_args(tmp_path)
    args.attempt_ceiling = None
    with pytest.raises(run_arm.DriverError):
        run_arm.execute(args, tap=_FakeTap(), launch=launch_that(_FakeTap()))


def test_the_budget_handed_to_the_harness_is_narrower_than_the_arm(tmp_path) -> None:
    """The harness stops itself before `paired` kills this driver, and the loss is recorded."""
    tap = _FakeTap()
    captured = {}

    def _launch(argv, *, cwd, env, timeout_seconds):
        captured["argv"] = list(argv)
        captured["timeout"] = timeout_seconds
        return {"argv": [str(item) for item in argv], "exitCode": 0, "timedOut": False,
                "started": True, "error": None, "seconds": 0.0, "stdout": "", "stderr": ""}

    args = scripted_args(tmp_path, ceiling=7, wall_clock_ms=10_000)
    run_arm.execute(args, tap=tap, launch=_launch)

    argv = captured["argv"]
    harness_clock = int(argv[argv.index("--max-wall-clock-ms") + 1])
    assert harness_clock < 10_000
    assert int(argv[argv.index("--max-requests") + 1]) == 7
    record = json.loads((tmp_path / "artifact" / run_arm.RUN_FILE).read_text(encoding="utf-8"))
    assert record["budget"]["armWallClockMs"] == 10_000
    assert record["budget"]["harnessWallClockMs"] == harness_clock
    assert captured["timeout"] == harness_clock / 1000.0


def test_the_credential_is_named_and_never_written(tmp_path, proxy_key) -> None:
    """`run.json` carries the variable's name; the value is not in any file the driver writes."""
    tap = _FakeTap()
    args = scripted_args(tmp_path)
    args.profile = str(proxy_profile(tmp_path))

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=[chat_row(1)]))

    record = json.loads((tmp_path / "artifact" / run_arm.RUN_FILE).read_text(encoding="utf-8"))
    assert record["profile"]["credentialEnv"] == "PET_PAIRED_TEST_KEY"
    for name in (run_arm.RUN_FILE, run_arm.USAGE_FILE, run_arm.ATTEMPTS_FILE):
        text = (tmp_path / "artifact" / name).read_text(encoding="utf-8")
        assert "PET_PAIRED_TEST_KEY=" not in text
        assert proxy_key not in text, f"{name} leaked the credential value"


def test_the_ledgers_never_copy_the_prompt(tmp_path) -> None:
    """An attempt ledger is a spend record: the request body stays in the tap's own wire log."""
    tap = _FakeTap()
    args = scripted_args(tmp_path)

    run_arm.execute(args, tap=tap, launch=launch_that(tap, rows=[chat_row(1), chat_row(2)]))

    for name in (run_arm.ATTEMPTS_FILE, run_arm.USAGE_FILE, run_arm.RUN_FILE):
        text = (tmp_path / "artifact" / name).read_text(encoding="utf-8")
        assert PROMPT_MARKER not in text, f"{name} copied the request body"
