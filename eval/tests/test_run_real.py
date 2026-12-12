"""`eval run` has a real branch, and it can only spend what it was handed.

D0 shipped `run` with a refusal behind it: `--profile` was read for presence and then
dropped, no suite declared the mode, and there was no request budget or wall clock to
state. So "the run branch was never executed" was true twice over — there was no branch,
and if there had been one it would have spent against a configuration nobody named.

What these tests fix in place:

* a refusal is a **reason code**, not a sentence, so a caller can tell "no budget" from
  "unknown suite" without reading English (`test_a_run_without_a_request_budget_is_refused`
  and friends);
* a profile may name any adapter the binary knows, and eval passes it through unchanged
  (`test_the_provider_reaches_the_harness_unchanged`) — eval is not allowed to pick one;
* a credential is an environment variable **name**; a key inside the profile file is
  refused (`test_a_profile_that_carries_a_key_is_refused`);
* the three real samples are pin-checked by `validate` like every other spec;
* and the three endings — finished, stopped at the budget, wrong answer — are recorded as
  what they were (`test_*_sample_*`).

The last three spawn the built `pet-harness` for one turn each. They are skipped only
when this tree has no build at all, which is the one condition under which no run of this
kind is possible.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval import harness_identity, pool

REPO = pool.REPO_ROOT
#: The build a real turn would spawn, through the one resolver: `PET_HARNESS_BIN` when it
#: is set, else this tree's build. The default is spelled here so the POSIX name keeps
#: working on a machine that has no `.exe`.
HARNESS = (harness_identity.binary_path() if harness_identity.configured()
           else REPO / "target" / "debug" / ("pet-harness.exe" if os.name == "nt"
                                             else "pet-harness"))
REAL_SUITES = ("real-smoke-pass", "real-smoke-budget", "real-smoke-fail")


# --------------------------------------------------------------------------- helpers
def _cli(args, *, env_extra=None) -> subprocess.CompletedProcess:
    merged = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"}
    merged.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "eval.cli", *args], cwd=str(REPO),
                          env=merged, capture_output=True, text=True,
                          encoding="utf-8", timeout=900, check=False)


def _payload(completed) -> dict:
    """The one JSON object `eval.cli` prints, whatever the exit code."""
    text = (completed.stdout or "").strip()
    if not text:
        raise AssertionError(f"no payload on stdout; stderr={completed.stderr[-2000:]!r}")
    try:
        return json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            raise
        return json.loads(text[start:])


def _reason(completed) -> str:
    payload = _payload(completed)
    return str(payload.get("reason") or "")


# ------------------------------------------------------------------- refusal contract
def test_a_run_without_a_request_budget_is_refused(tmp_path):
    """A gate that spends money must say how much before it starts."""
    completed = _cli(["run", "--suite", REAL_SUITES[0], "--profile", "local-scripted",
                      "--out", str(tmp_path / "x"), "--wall-clock-ms", "60000"])
    assert completed.returncode == 2, (completed.returncode, completed.stdout[-800:])
    assert _reason(completed) == "budget-required"


def test_a_run_without_a_wall_clock_is_refused(tmp_path):
    completed = _cli(["run", "--suite", REAL_SUITES[0], "--profile", "local-scripted",
                      "--out", str(tmp_path / "x"), "--budget-requests", "1"])
    assert completed.returncode == 2, (completed.returncode, completed.stdout[-800:])
    assert _reason(completed) == "wall-clock-required"


def test_a_run_without_a_profile_is_refused(tmp_path):
    completed = _cli(["run", "--suite", REAL_SUITES[0], "--out", str(tmp_path / "x"),
                      "--budget-requests", "1", "--wall-clock-ms", "60000"])
    assert completed.returncode == 2
    assert _reason(completed) == "profile-required"


def test_an_unknown_profile_is_refused(tmp_path):
    completed = _cli(["run", "--suite", REAL_SUITES[0], "--profile", "no-such-profile",
                      "--out", str(tmp_path / "x"), "--budget-requests", "1",
                      "--wall-clock-ms", "60000"])
    assert completed.returncode == 2, (completed.returncode, completed.stdout[-800:])
    assert _reason(completed) == "profile-unknown"
    assert not (tmp_path / "x" / "result.json").exists(), "a refusal must not leave a bundle"


def test_a_suite_that_declares_no_run_mode_is_refused(tmp_path):
    """`selftest` and `run` stay different permissions; a fixture gate is not a spend."""
    completed = _cli(["run", "--suite", "gate-h0b", "--profile", "local-scripted",
                      "--out", str(tmp_path / "x"), "--budget-requests", "1",
                      "--wall-clock-ms", "60000"])
    assert completed.returncode == 2
    assert _reason(completed) == "suite-mode-unsupported"


def test_a_profile_that_carries_a_key_is_refused(tmp_path):
    """A key in a file is a key in git. Only the environment variable's name is allowed."""
    profile = tmp_path / "leaky.json"
    profile.write_text(json.dumps({
        "profileId": "leaky", "provider": "openai", "model": "m",
        "baseUrl": "http://127.0.0.1:9/v1", "endpointMode": "proxy",
        "credentialEnv": "PET_EVAL_LEAKY_KEY", "apiKey": "sk-not-a-real-key-but-a-leak",
    }), encoding="utf-8")
    completed = _cli(["run", "--suite", REAL_SUITES[0], "--profile", str(profile),
                      "--out", str(tmp_path / "x"), "--budget-requests", "1",
                      "--wall-clock-ms", "60000"])
    assert completed.returncode == 2, (completed.returncode, completed.stdout[-800:])
    assert _reason(completed) == "profile-invalid"
    assert "apiKey" in (completed.stdout + completed.stderr)


# ------------------------------------------------------------- provider neutrality
def test_the_provider_reaches_the_harness_unchanged():
    """Whatever adapter a profile names is the one the harness is asked for.

    Eval's job is to hand over a declaration, not to have a favourite. A profile naming an
    adapter this build has never heard of must reach the binary as written — the refusal
    is then the binary's own, on the record, instead of a silent fallback to `openai`.
    """
    from eval import profile as profile_module

    for provider in ("openai", "anthropic", "gemini", "an-adapter-that-does-not-exist"):
        document = {"profileId": "p", "provider": provider, "model": "m",
                    "baseUrl": "http://127.0.0.1:9/v1", "endpointMode": "proxy",
                    "credentialEnv": "PET_EVAL_KEY"}
        assert profile_module.load_document(document).provider == provider


def test_the_model_declaration_travels_with_the_profile():
    """A model's window is declared, never defaulted — the profile is where it is stated."""
    from eval import profile as profile_module

    document = {"profileId": "p", "provider": "openai", "model": "m",
                "baseUrl": "http://127.0.0.1:9/v1", "endpointMode": "proxy",
                "credentialEnv": "PET_EVAL_KEY", "contextWindow": 65536,
                "maxOutputTokens": 4096,
                "capabilities": {"imageInput": False, "toolCalling": True}}
    resolved = profile_module.load_document(document)
    config = resolved.model_config()
    assert config == {"models": {"m": {"contextWindow": 65536, "maxOutputTokens": 4096,
                                      "capabilities": {"imageInput": False,
                                                       "toolCalling": True}}}}


def test_a_shipped_profile_records_no_credential_value():
    from eval import profile as profile_module

    resolved = profile_module.load_profile("local-scripted")
    assert resolved.credential_env == "PET_EVAL_LOCAL_KEY"
    rendered = json.dumps(resolved.record(), ensure_ascii=False)
    assert "PET_EVAL_LOCAL_KEY" in rendered
    assert not any(token in rendered for token in ("sk-", "Bearer ", "password"))


class SpawnCaptured(Exception):
    pass


@pytest.fixture
def scenario_spawn(monkeypatch):
    from eval.lanes.real import run_one

    driver = run_one.run_scenario
    monkeypatch.syspath_prepend(str(driver.H0C / "common"))
    monkeypatch.syspath_prepend(str(driver.H0C / "fx4" / "runners"))
    import bundle45

    monkeypatch.setenv("PET_EVAL_TEST_ONLY_KEY", "synthetic-test-value")
    monkeypatch.delenv("FX1_REAL_BASE_URL", raising=False)
    monkeypatch.delenv("FX1_REAL_MODEL", raising=False)
    monkeypatch.setattr(harness_identity, "binary_path", lambda *_a, **_kw: Path(sys.executable))
    monkeypatch.setattr(bundle45, "leftover_processes", lambda *_: [])
    monkeypatch.setattr(bundle45, "disk_free_bytes", lambda *_: bundle45.SLACK_BYTES)

    def capture(process):
        raise SpawnCaptured(process.argv)

    monkeypatch.setattr(bundle45.Process, "start", capture)
    return run_one


@pytest.mark.parametrize(("window", "output"), [(1048576, 32768), (65536, 4096)])
def test_profile_limits_reach_the_harness_spawn(tmp_path, scenario_spawn, window, output):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({
        "profileId": "limits", "provider": "openai", "model": "test-model",
        "endpointMode": "proxy", "baseUrl": "http://127.0.0.1:9/v1",
        "credentialEnv": "PET_EVAL_TEST_ONLY_KEY", "contextWindow": window,
        "maxOutputTokens": output, "capabilities": {"toolCalling": True},
    }), encoding="utf-8")
    with pytest.raises(SpawnCaptured) as captured:
        scenario_spawn.run(SimpleNamespace(
            suite=REAL_SUITES[0], profile=str(path), out=str(tmp_path / "out"),
            label="limits", budget_requests=4, wall_clock_ms=120000,
        ))

    argv = captured.value.args[0]
    model_args = argv[argv.index("--api-key-env") + 2:argv.index("--task")]
    assert model_args == ["--model-config", str(tmp_path / "out" / "limits"
                                               / "_profile" / "model-config.json")]
    config_path = Path(model_args[1])
    model = argv[argv.index("--model") + 1]
    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "models": {model: {"contextWindow": window, "maxOutputTokens": output,
                           "capabilities": {"toolCalling": True}}},
    }
    assert not {"--context-window", "--max-output-tokens", "--capabilities"} & set(argv)


def test_harness_spawn_without_profile_keeps_default_args(tmp_path, scenario_spawn):
    spec = scenario_spawn.scenario_spec.load(
        pool.EVAL_ROOT / "lanes" / "real" / "specs" / "answer.json")
    with pytest.raises(SpawnCaptured) as captured:
        scenario_spawn.run_scenario.execute(spec, SimpleNamespace(
            label="default", out=str(tmp_path / "out"), endpoint="fake", upstream="",
            api_key_env="PET_EVAL_TEST_ONLY_KEY", model="", fake_turns="", fake_text="test",
            force=False, inherit_from=None,
        ))

    argv = captured.value.args[0]
    assert argv[argv.index("--provider"):argv.index("--task")] == [
        "--provider", "openai", "--model", "fx1-tap-model",
        "--base-url", argv[argv.index("--base-url") + 1],
        "--api-key-env", "PET_EVAL_TEST_ONLY_KEY",
        "--context-window", "131072", "--max-output-tokens", "8192",
        "--capabilities", '{"imageInput": false, "toolCalling": true}',
    ]


# --------------------------------------------------------------- pins and manifest
def test_the_release_manifest_names_the_real_samples():
    """A sample nothing validates is a sample whose pins nobody re-reads."""
    from eval import core

    manifest = core.read_json(pool.EVAL_ROOT / "suites" / "release45.json")
    for suite_id in REAL_SUITES:
        assert suite_id in manifest["suites"], f"{suite_id} is not in the release manifest"


def test_the_real_samples_are_pin_checked(tmp_path):
    """`validate` over just these three suites: their own pins must be clean.

    The whole release manifest is checked separately, and it is not this lane's to fix:
    the 107 binary pins name a build artifact that another lane rebuilds, so a stale binary
    pin there says "the tree was rebuilt", not "this sample moved". Filtering the manifest
    here keeps that external fact from being mistaken for a defect in the new samples.
    """
    manifest = tmp_path / "real-only.json"
    manifest.write_text(json.dumps({"manifestId": "real-only", "suites": list(REAL_SUITES)}),
                        encoding="utf-8")
    completed = _cli(["validate", "--manifest", str(manifest)])
    payload = _payload(completed)
    assert payload["staleCount"] == 0, json.dumps(payload, ensure_ascii=False)[-3000:]
    assert payload["ok"] is True, json.dumps(payload, ensure_ascii=False)[-3000:]
    assert completed.returncode == 0
    for suite in payload["suites"]:
        assert suite["specs"] == 1, suite
        assert suite["pinVersion"] == "eval-tree-1"


# ------------------------------------------------------------------------ real runs
needs_build = pytest.mark.skipif(
    not HARNESS.is_file(), reason="this tree has no built pet-harness, so no turn can run")


def _run_suite(suite_id, out, requests, wall_ms=120000):
    return _cli(["run", "--suite", suite_id, "--profile", "local-scripted",
                 "--out", str(out), "--budget-requests", str(requests),
                 "--wall-clock-ms", str(wall_ms)])


def _cells(completed) -> list:
    return _payload(completed)["cells"]


@needs_build
def test_a_finished_sample_records_its_real_request_count(tmp_path):
    """One sample, an explicit profile, a stated budget: the numbers are measured."""
    completed = _run_suite(REAL_SUITES[0], tmp_path / "pass", requests=4)
    payload = _payload(completed)
    assert completed.returncode == 0, (completed.returncode, completed.stdout[-3000:])
    cell = _cells(completed)[0]
    assert cell["status"] == "pass", cell
    assert cell["verifierVerdict"] == "pass", cell
    assert cell["realProviderCalls"] == 0, "a scripted endpoint is never a real call"
    assert cell["tapRequests"] >= 2, f"the turn took {cell['tapRequests']} request(s)?"
    assert payload["budget"] == {"requestsRequested": 4, "wallClockMs": 120000}
    result = json.loads((tmp_path / "pass" / "result.json").read_text(encoding="utf-8"))
    assert result["mode"] == "run"
    assert (tmp_path / "pass" / "manifest.json").is_file()


@needs_build
def test_a_one_request_budget_ends_at_the_budget_instead_of_crashing(tmp_path):
    """The budget is a terminal state, not a crash: named, counted, and on the record."""
    completed = _run_suite(REAL_SUITES[1], tmp_path / "budget", requests=1)
    cell = _cells(completed)[0]
    assert completed.returncode == 0, (completed.returncode, completed.stdout[-3000:])
    assert cell["status"] == "pass", cell
    assert cell["budgetStop"] is True, cell
    assert cell["modelCalls"] <= 2, (
        "one work request plus at most one wrap-up request, per `pet-harness help`")
    assert cell["tapRequests"] == cell["modelCalls"], cell


@needs_build
def test_a_wrong_answer_is_recorded_as_a_failure(tmp_path):
    """The counterfactual: a sample that does the work wrong must not come out green."""
    completed = _run_suite(REAL_SUITES[2], tmp_path / "fail", requests=4)
    cell = _cells(completed)[0]
    assert completed.returncode == 1, (completed.returncode, completed.stdout[-3000:])
    assert cell["status"] == "fail", cell
    assert cell["verifierVerdict"] == "fail", cell
    assert cell["failedCriteria"], "a failure must name the fact that did not hold"


# ------------------------------------------------------------------- the rollback
def test_the_rollback_tool_restores_both_pin_spellings():
    """`unpin` has to find a pin written as `sha256:<hex>` *and* as bare `<hex>`.

    The history records the prefixed spelling; fx3's dialect writes bare hex. A revert that
    knew only one of them reported 11 of 107 sites as "already reverted", which is the
    difference between a rollback that works and one that says it did.
    """
    from eval.tools import unpin

    old = "a" * 64
    new = "b" * 64
    document = {
        "fixture": {"source": "x", "fingerprint": "sha256:" + new},
        "surface": {"binaryFingerprint": new},
        "pinHistory": [{"old": "sha256:" + old, "new": "sha256:" + new}],
    }
    hits = unpin.walk_replace(document, "sha256:" + old, "sha256:" + new)
    assert document["fixture"]["fingerprint"] == "sha256:" + old
    assert document["surface"]["binaryFingerprint"] == old, "the bare spelling was missed"
    assert document["pinHistory"][0]["new"] == "sha256:" + new, (
        "the move record is the evidence that the move happened; it must survive")
    assert sorted(hits) == ["fixture.fingerprint", "surface.binaryFingerprint"]
