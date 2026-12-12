"""Suite execution: one run directory, real exit codes, no silent retries.

Three rules this module enforces:

* **A step's exit code is the step's verdict.** No parsing of log text to decide whether a
  lane passed; the lane's own process exit code and its declared expectations are the
  evidence, and both are recorded.
* **`--out` is never overwritten.** A run directory that already holds a bundle is
  refused, because two runs in one directory is how "the second run reproduced it" gets
  claimed from the first run's files.
* **A missing sample is a failure, not a smaller suite.** `expected.cells` is compared
  with what the run produced, and a short run exits nonzero. A step-backed suite has no
  cell matrix, so it states its size as `expected.cases` and each step names the counts it
  prints (`counts`); the sum must equal the declaration, or the run is red. A declaration
  with nothing to compare it against is refused before the first step starts.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import bundle, core, pool, spec as spec_module, verify

EVAL_ROOT = pool.EVAL_ROOT

#: How much of a step's stdout is echoed to the console. The full text is on disk.
ECHO_LINES = 40


class SuiteError(RuntimeError):
    """The suite cannot be run as declared."""


def load_manifest(path) -> dict:
    path = Path(path)
    if not path.is_file():
        raise SuiteError(f"manifest {path} does not exist")
    raw = core.read_json(path)
    if "suites" not in raw:
        raise SuiteError(f"{path.name}: no `suites` list")
    if not raw["suites"]:
        raise SuiteError(f"{path.name}: `suites` is empty, so nothing would be judged")
    return raw


def suites_dir() -> Path:
    """Where suite manifests live. `PET_EVAL_SUITES` overrides it.

    The override exists so a test can hand `validate` a deliberately broken suite without
    writing a broken manifest into the shipped tree — a gate you can only test by breaking
    the real thing is a gate nobody tests.
    """
    override = os.environ.get("PET_EVAL_SUITES")
    return Path(override) if override else (EVAL_ROOT / "suites")


def load_suite(suite_id, manifest: dict | None = None) -> dict:
    """A suite by exact id. An unknown id is an error, never a wildcard."""
    if manifest is not None and suite_id not in manifest.get("suites", []):
        raise SuiteError(f"suite {suite_id!r} is not in the manifest")
    path = suites_dir() / f"{suite_id}.json"
    if not path.is_file():
        raise SuiteError(
            f"unknown suite {suite_id!r}: {path.name} does not exist. "
            f"Known suites: {[p.stem for p in sorted(suites_dir().glob('*.json')) if p.stem != 'release45']}"
        )
    suite = core.read_json(path)
    if suite.get("suiteId") != suite_id:
        raise SuiteError(f"{path.name}: suiteId {suite.get('suiteId')!r} != {suite_id!r}")
    return suite


def suite_specs(suite: dict) -> list:
    """Every spec the suite declares, by glob, sorted. Empty is an error."""
    globs = suite.get("specGlobs") or []
    found = []
    for pattern in globs:
        # An absolute glob is how a test points a suite at a throwaway copy; `Path.glob`
        # refuses absolute patterns, so the parent is enumerated instead.
        candidate = Path(pattern)
        if candidate.is_absolute():
            found.extend(sorted(candidate.parent.glob(candidate.name)))
        else:
            found.extend(sorted(EVAL_ROOT.glob(pattern)))
    unique = sorted({path.resolve() for path in found})
    if globs and not unique:
        raise SuiteError(f"{suite['suiteId']}: specGlobs {globs} matched no spec")
    return unique


#: Placeholders a `run` adapter may use. `selftest` passes none of them, so a step that
#: names one and is run in that mode keeps the placeholder and fails loudly instead of
#: running against an empty string.
RUN_PARAMS = ("profile", "budgetRequests", "wallClockMs")


def _expand(value, run_dir: Path, params: dict | None = None) -> str:
    text = str(value).replace("{run}", str(run_dir)).replace("{runLabel}", run_dir.name)
    for key, item in (params or {}).items():
        text = text.replace("{" + key + "}", str(item))
    return text


def _script_env() -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _run_step(step: dict, run_dir: Path, timeout: int, params: dict | None = None) -> dict:
    script = EVAL_ROOT / step["script"]
    if not script.is_file():
        return {"id": step.get("id"), "script": step.get("script"), "exitCode": None,
                "status": verify.INFRA, "error": f"{script} does not exist", "seconds": 0.0}
    argv = [sys.executable, str(script)] + [_expand(a, run_dir, params)
                                            for a in step.get("args") or []]
    started = time.time()
    try:
        completed = subprocess.run(argv, cwd=str(EVAL_ROOT), env=_script_env(),
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=timeout)
        stdout, stderr, code = completed.stdout, completed.stderr, completed.returncode
        timed_out = False
    except subprocess.TimeoutExpired as expired:
        stdout = (expired.stdout or "") if isinstance(expired.stdout, str) else ""
        stderr = (expired.stderr or "") if isinstance(expired.stderr, str) else ""
        code, timed_out = None, True
    seconds = round(time.time() - started, 2)
    log = run_dir / "steps" / f"{step.get('id') or script.stem}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"$ {sys.executable} {script} {' '.join(step.get('args') or [])}\n"
                   f"exit={code} timedOut={timed_out}\n"
                   f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n", encoding="utf-8")
    record = {
        "id": step.get("id") or script.stem,
        "script": step["script"],
        "args": step.get("args") or [],
        "exitCode": code,
        "timedOut": timed_out,
        "seconds": seconds,
        "log": str(log),
        "expect": step.get("expect"),
        "expectMismatch": [],
        "counts": {},
        "countMismatch": [],
    }
    if timed_out:
        record["status"] = verify.INFRA
        record["error"] = f"timed out after {timeout}s"
    else:
        record["status"] = verify.PASS if code == 0 else verify.FAIL
    for key, want in (step.get("expect") or {}).items():
        actual = _find_number(stdout, key)
        if actual is None or int(actual) != int(want):
            record["expectMismatch"].append({"key": key, "expected": want, "actual": actual})
            record["status"] = verify.FAIL
    # The counts a step contributes to its suite's `expected.cases`. Read from the step's own
    # stdout, which is gone by the time the runner sums them, and recorded either way: a key
    # that stopped being printed is a case that stopped being accounted for.
    for key in step.get("counts") or []:
        actual = _find_number(stdout, key)
        record["counts"][key] = actual
        if actual is None:
            record["countMismatch"].append({"key": key, "actual": None})
            if record["status"] != verify.INFRA:
                record["status"] = verify.FAIL
    record["tail"] = stdout.strip().splitlines()[-ECHO_LINES:]
    return record


def _find_number(text: str, key: str):
    """Find `"key": <int>` in a lane's printed summary, wherever it printed it."""
    marker = f'"{key}"'
    position = text.rfind(marker)
    if position < 0:
        return None
    rest = text[position + len(marker):]
    digits = ""
    for char in rest:
        if char.isdigit():
            digits += char
        elif digits:
            break
    return int(digits) if digits else None


def _cells_from_scoreboard(path: Path) -> list:
    if not path.is_file():
        return []
    raw = core.read_json(path)
    cells = []
    for item in raw.get("cells") or []:
        cell = {
            "cellId": f"{item.get('scenario')}/{item.get('sample')}"
                      f"@{item.get('attempt', 'attempt-1')}",
            "scenario": item.get("scenario"),
            "sample": item.get("sample"),
            "attempt": item.get("attempt") or "attempt-1",
            "status": item.get("status"),
            "failedCriteria": item.get("failedCriteria"),
            "reason": item.get("reason"),
            "exitCode": item.get("exitCode", (item.get("run") or {}).get("exitCode")),
            "terminalState": item.get("terminalState"),
            "modelCalls": item.get("modelCalls"),
        }
        # Everything else the lane measured is carried through: a run cell that reports
        # only pass/fail loses the facts a reader needs to tell "stopped at the budget"
        # from "answered wrong", and `compare` ignores keys it does not use.
        for key, value in item.items():
            if key in cell or not isinstance(value, (str, int, float, bool, type(None))):
                continue
            cell[key] = value
        cells.append(cell)
    return cells


def prepare_out(out_dir: Path) -> None:
    """Refuse to write into a directory that already holds a bundle."""
    out_dir = Path(out_dir)
    if (out_dir / "manifest.json").is_file() or (out_dir / "result.json").is_file():
        raise SuiteError(
            f"{out_dir} already holds a bundle; pass a new --out. Overwriting is how one "
            "run's verdicts get attributed to another run's samples"
        )


def run_suite(suite_id, *, out_dir, manifest=None, mode="selftest", timeout=3600,
              params=None, record=None) -> dict:
    """Execute one suite and write its bundle. Returns the result payload.

    `params` is what a `run` adapter needs stated rather than guessed: the profile it may
    spend against, the request ceiling and the wall clock. A suite in `selftest` mode is
    given none of them, so a `run` placeholder in a fixture gate fails loudly instead of
    silently expanding to an empty string.

    `record` is a JSON-safe dictionary the caller wants in `result.json` beside the cells --
    for `run`, the profile (with the credential named, never included) and the budgets. The
    runner does not interpret it: which facts describe a spend is the caller's question, and
    a runner that composed them would start knowing about providers.
    """
    suite = load_suite(suite_id, manifest)
    if mode not in (suite.get("modes") or []):
        raise SuiteError(
            f"suite {suite_id} does not support mode {mode!r}; it declares {suite.get('modes')}. "
            "`run` means real provider calls and needs `--profile`"
        )
    params = dict(params or {})
    if mode == "run":
        missing = [key for key in RUN_PARAMS if not params.get(key)]
        if missing:
            raise SuiteError(
                f"suite {suite_id} cannot be run without {missing}: a real turn needs a "
                "profile it may spend against and a stated request ceiling and wall clock"
            )
    out_dir = Path(out_dir)
    prepare_out(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    expected = suite.get("expected") or {}
    declared_cases = expected.get("cases")
    steps_declaring = [step.get("id") or step.get("script") for step in suite.get("steps") or []
                       if step.get("counts")]
    if declared_cases is not None and not suite.get("adapter"):
        # A step-backed suite's size is whatever its steps counted, so a declared
        # `expected.cases` is only a number unless the steps say which printed counts add up
        # to it. `gate-fx4` declared 72 while its steps printed 15+13+3+60: nothing compared
        # the two, so the label survived every change to the matrix under it.
        if not steps_declaring:
            raise SuiteError(
                f"{suite_id}: declares expected.cases={declared_cases} but no step declares "
                "`counts`, so nothing compares the declaration with what ran. Name the keys "
                "each step prints (e.g. {\"counts\": [\"redRejected\", \"checks\"]}) or drop "
                "the declaration: a size nobody checks is a label, not a denominator"
            )

    specs = suite_specs(suite)
    started = time.time()
    steps = []
    adapter = suite.get("adapter")
    if adapter:
        step = {"id": suite_id, "script": adapter["script"], "args": list(adapter.get("args") or [])}
        if adapter.get("specsAsArgs"):
            step["args"] = [str(path) for path in specs] + step["args"]
        steps.append(_run_step(step, out_dir, timeout, params))
    for step in suite.get("steps") or []:
        steps.append(_run_step(step, out_dir, timeout, params))

    cells = []
    scoreboard = (adapter or {}).get("scoreboard")
    if scoreboard:
        cells = _cells_from_scoreboard(out_dir / scoreboard.replace("{run}/", ""))
    if scoreboard:
        # A scoreboard-backed suite is judged cell by cell; a short run is a failure.
        planned = int(expected.get("cells") or len(cells) or 0)
        summary = verify.summarize(cells, planned=planned)
        cases = None
    else:
        # A step-backed suite has no cell matrix, and inventing one ("one cell per step")
        # would understate a step that covers 50 cases. Its evidence is the step records
        # and the counts each step was required to print; `planned` stays 0 so nothing
        # downstream can read a cell success rate out of it.
        if expected.get("cells"):
            raise SuiteError(
                f"{suite_id}: declares expected.cells but has no scoreboard adapter; "
                "a suite with no cell matrix cannot promise cells"
            )
        planned = 0
        summary = verify.summarize([], planned=None)
        summary["planned"] = 0
        # `expected.cases` is compared with what the steps actually counted, so a declared
        # size cannot outlive the matrix under it (gate-fx4 said 72 while its steps printed
        # 15+13+3+60 and nothing looked).
        counted = sum(value for step in steps
                      for value in (step.get("counts") or {}).values()
                      if isinstance(value, int))
        declared = int(declared_cases) if declared_cases is not None else None
        cases = {"declared": declared, "counted": counted if declared is not None else None,
                 "byStep": {step["id"]: step.get("counts") or {} for step in steps
                            if step.get("counts")},
                 "ok": declared is None or counted == declared}
        if not cases["ok"]:
            cases["why"] = (f"{suite_id} declares expected.cases={declared} but its steps "
                            f"counted {counted}: the declaration and the matrix disagree")
    failed_steps = [s for s in steps if s["status"] != verify.PASS]
    result = {
        "suiteId": suite_id,
        "mode": mode,
        "level": suite.get("level"),
        "pinVersion": suite.get("pinVersion"),
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
        "seconds": round(time.time() - started, 2),
        "planned": planned,
        "plannedCases": (suite.get("expected") or {}).get("cases"),
        "cases": cases,
        "cells": cells,
        "summary": summary,
        "steps": steps,
        "failedSteps": [s["id"] for s in failed_steps],
        "providerCalls": suite.get("providerCalls"),
    }
    if scoreboard:
        code = verify.exit_code(summary)
    else:
        cases_ok = cases is None or cases["ok"]
        code = 0 if (not failed_steps and cases_ok) else 1
    result["exitCode"] = code
    result["exitCode"] = code
    if record:
        result["runRecord"] = dict(record)
    bundle.write(out_dir, suite=suite, spec_paths=specs, result=result,
                 notes=[f"mode={mode}", f"steps={len(steps)}"])
    return result
