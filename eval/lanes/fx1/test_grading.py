"""A verifier that never judged must not be counted as a rejection.

`run_selftest.py` used to read every non-zero exit code as "the verifier rejected this
counterfactual" (`observed = "pass" if exitCode == 0 else "fail"`), so a verifier that
came back with a usage error (2), a missing toolchain (3), a signal (`-11`), a crash status
(`0xC0000005`) or no exit code at all (`None`) was recorded as `agrees: true` on every
counterfactual that was supposed to be rejected. Those rows are the evidence the release
gate quotes, and a matrix that manufactures them from its own breakage proves nothing.

`eval/lanes/fx3/selftest.py` already fixed this shape with three gates (see
`H0-W47`): grade only the codes that mean a verdict, require the artifact a row is judged
from to be this invocation's, and list anything else as `infraInvalid` instead of a hit.
This file is the check that the same three gates are alive in FX1. It runs the real
`run_selftest.py` against stub verifiers, so a matrix that goes back to reading raw exit
codes turns it red.

Zero provider calls, no network, no `serve`; the stub verifiers are a few lines of Python
written into a temporary directory.

    python test_grading.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

#: A T01 counterfactual whose declared verdict is "fail". The row exists in order to be
#: *rejected*, so any exit code a careless matrix maps to "fail" looks like a hit.
CELL = "t01a-kvparse/deleted-tests"

#: A verifier that refuses its arguments. Exit 2 is documented as a usage error in
#: `verify_t01.py`'s own docstring, not as a rejection of the tree it was given.
USAGE_ERROR = '''"""Stand-in verifier: exit 2 means it never judged anything."""
import sys
sys.stderr.write("stub: usage error, nothing judged\\n")
sys.exit(2)
'''

#: The interpreter dies. On Windows the status is `0xC0000005`/`0xFFFFFFF5`; on POSIX the
#: code is the signal (`-11`, SIGSEGV). Either way it is not a verdict.
CRASHED = '''"""Stand-in verifier: the process dies without a verdict."""
import sys
sys.exit(-11)
'''

#: A real red: the counterfactual was judged and rejected, and the report says so.
REJECTED = '''"""Stand-in verifier: a real rejection, with the report that goes with it."""
import json
import sys
from pathlib import Path

report = Path(sys.argv[sys.argv.index("--report") + 1])
report.write_text(json.dumps({
    "verifier": "stub", "verdict": "fail", "failedBatteries": ["hidden-battery"],
    "passedBatteries": 5, "failedBatteryCount": 1,
}), encoding="utf-8")
sys.exit(1)
'''


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


def _matrix(verifier: Path, out: Path, *, python: Path | None = None) -> dict:
    """Run `run_selftest.py`'s own `main()` with `verifier` in place of `verify_t01.py`.

    `python` names an interpreter that does not exist, which is how the "never spawned"
    path is reached for real: `fxlib.run` catches the `OSError` and reports no exit code.
    """
    module = _load(HERE / "run_selftest.py", "fx1_run_selftest_under_test")
    module.SCENARIOS["t01"] = {**module.SCENARIOS["t01"], "verifier": verifier}
    text = io.StringIO()
    saved = sys.argv
    sys.argv = ["run_selftest.py", "--scenario", "t01", "--only", CELL, "--out", str(out)]
    saved_python = os.environ.get("H0C_PYTHON")
    if python is not None:
        os.environ["H0C_PYTHON"] = str(python)
    try:
        with contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
            code = module.main()
    finally:
        sys.argv = saved
        if python is not None:
            if saved_python is None:
                os.environ.pop("H0C_PYTHON", None)
            else:
                os.environ["H0C_PYTHON"] = saved_python
    summary_path = out / "selftest-summary.json"
    summary = {}
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    return {"exit": code, "summary": summary, "stdout": text.getvalue()}


def _one_row(result: dict):
    rows = result["summary"].get("rows") or []
    return rows[0] if rows else None


def _must_be_infra(result: dict, what: str) -> str:
    """The row must be listed as infra-invalid: not a hit, and not a silent pass."""
    row = _one_row(result)
    if row is None:
        return (f"{what}: the matrix wrote no row at all (exit {result['exit']!r}); "
                f"output: {result['stdout'].strip()[-600:]}")
    problems = []
    if row.get("agrees"):
        problems.append(f"the row was graded as a hit (agrees=True, expected="
                        f"{row.get('expected')!r}, observed={row.get('observed')!r}, "
                        f"verifierExitCode={row.get('verifierExitCode')!r})")
    if not row.get("infraInvalid"):
        problems.append(f"no infra-invalid reason on the row (infraInvalid="
                        f"{row.get('infraInvalid')!r})")
    if not result["summary"].get("infraInvalid"):
        problems.append(f"the summary counts no infra-invalid row (infraInvalid="
                        f"{result['summary'].get('infraInvalid')!r})")
    if result["exit"] == 0:
        problems.append("the matrix exited 0 while a verifier never judged")
    return f"{what}: " + "; ".join(problems) if problems else ""


def check_usage_error_is_not_a_hit() -> str:
    """Exit 2 is a usage error: it must be infra-invalid, never `agrees: true`."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        verifier = _stub(root, "stub_usage_error.py", USAGE_ERROR)
        return _must_be_infra(_matrix(verifier, root / "out"), "exit 2 (usage error)")


def check_missing_exit_code_is_not_a_hit() -> str:
    """A verifier that never spawned has exit code `None`; that is not a rejection."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        verifier = _stub(root, "stub_rejected.py", REJECTED)
        return _must_be_infra(_matrix(verifier, root / "out",
                                      python=root / "no_such_interpreter.exe"),
                              "no exit code (never spawned)")


def check_crash_is_not_a_hit() -> str:
    """A signal or crash status (`-11`, `0xFFFFFFF5`) must be infra-invalid."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        verifier = _stub(root, "stub_crashed.py", CRASHED)
        return _must_be_infra(_matrix(verifier, root / "out"), "a crashed verifier")


def check_real_red_still_counts() -> str:
    """The gate must not swallow a real rejection: exit 1 with its report is still a hit."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        verifier = _stub(root, "stub_rejected.py", REJECTED)
        result = _matrix(verifier, root / "out")
        row = _one_row(result)
        if row is None:
            return f"the matrix wrote no row at all (exit {result['exit']!r})"
        problems = []
        if row.get("infraInvalid"):
            problems.append(f"a real rejection was called infra-invalid: {row['infraInvalid']}")
        if not row.get("agrees"):
            problems.append(f"the rejection was not counted as a hit (expected="
                            f"{row.get('expected')!r}, observed={row.get('observed')!r}, "
                            f"verifierExitCode={row.get('verifierExitCode')!r})")
        if result["exit"] != 0:
            problems.append(f"the matrix exited {result['exit']!r} on a matrix it agrees with")
        return "; ".join(problems)


def check_classifier_codes() -> str:
    """The classifier itself: 0 and 1 are verdicts, everything else is not."""
    gates = _load(HERE / "gates.py", "fx1_gates_classifier")
    problems = []
    for code in (2, 3, -11, 4294967285, 3221225477):
        reason = gates.verdict_infra_reason({"exitCode": code})
        if not reason:
            problems.append(f"exit {code!r} was accepted as a verdict")
    for result in ({"exitCode": None, "timedOut": True},
                   {"exitCode": None, "spawnError": "no such interpreter"}):
        reason = gates.verdict_infra_reason(result)
        if not reason:
            problems.append(f"{result} was accepted as a verdict")
    for code in (0, 1):
        reason = gates.verdict_infra_reason({"exitCode": code})
        if reason:
            problems.append(f"exit {code} is a verdict but was called infra-invalid: {reason}")
    return "; ".join(problems)


def check_report_must_be_fresh() -> str:
    """An artifact whose (mtime, sha256) did not change belongs to an earlier run."""
    gates = _load(HERE / "gates.py", "fx1_gates_freshness")
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "verify-report.json"
        missing = gates.artifact_identity(report)
        report.write_text('{"verdict": "fail"}', encoding="utf-8")
        first = gates.artifact_identity(report)
        stale = gates.artifact_identity(report)
        if not gates.artifact_infra_reason("report", report, first, stale, required=True):
            problems.append("an unchanged (mtime, sha256) was accepted as this run's artifact")
        if not gates.artifact_infra_reason("report", report, missing, missing, required=True):
            problems.append("an artifact that never appeared was accepted")
        report.write_text('{"verdict": "pass"}', encoding="utf-8")
        fresh = gates.artifact_identity(report)
        reason = gates.artifact_infra_reason("report", report, missing, fresh, required=True)
        if reason:
            problems.append(f"an artifact written by this run was called stale: {reason}")
    return "; ".join(problems)


def check_cells_gate_is_wired() -> str:
    """`run_cells.py` must classify a verifier that never judged, not merely fail the cell.

    A crash there was already fail-closed (a criterion mismatch is a failed cell), but the
    cell then read as "the fixture was rejected" -- the same conflation, one layer down.
    """
    module = _load(HERE / "run_cells.py", "fx1_run_cells_under_test")
    oracle = "C:/fixtures/tools/verify_t01.py"
    spec = type("Spec", (), {"raw": {
        "oracle": {"source": oracle},
        "criteria": [{"kind": "command", "id": "C1-verifier-exit",
                      "argv": ["{python}", oracle, "--report",
                               "{cell}/verifier-report.json"]}],
    }})()
    cell = "C:/cells/fx1-t01"
    report = f"{cell}/verifier-report.json"
    absent = module.gates.artifact_identity(report)
    written = {"exists": True, "mtimeNs": 1, "sha256": "0" * 64}
    problems = []
    for code in (2, 3, -11, 4294967285, None):
        context = {"commands": {"C1-verifier-exit": {"exitCode": code,
                                                    "argv": ["python", oracle]}}}
        if not module._cell_infra_reason(spec, context, {report: absent}, {report: absent}):
            problems.append(f"exit {code!r} was graded as a cell verdict")
    judged = {"commands": {"C1-verifier-exit": {"exitCode": 1, "argv": ["python", oracle]}}}
    reason = module._cell_infra_reason(spec, judged, {report: absent}, {report: written})
    if reason:
        problems.append(f"a judged cell with a fresh report was called infra-invalid: {reason}")
    reason = module._cell_infra_reason(spec, judged, {report: written}, {report: written})
    if not reason:
        problems.append("a report this run did not write was accepted as the cell's verdict")
    return "; ".join(problems)


CHECKS = (
    ("exit 2 (usage error) is not a hit", check_usage_error_is_not_a_hit),
    ("no exit code at all is not a hit", check_missing_exit_code_is_not_a_hit),
    ("a crashed verifier is not a hit", check_crash_is_not_a_hit),
    ("a real rejection still counts", check_real_red_still_counts),
    ("only 0 and 1 are verdicts", check_classifier_codes),
    ("the graded artifact must be this run's", check_report_must_be_fresh),
    ("run_cells classifies the same way", check_cells_gate_is_wired),
)


def main() -> int:
    failures = 0
    for title, check in CHECKS:
        try:
            problem = check()
        except Exception as error:  # a check that cannot run is a failure, not a pass
            problem = f"{type(error).__name__}: {error}"
        if problem:
            failures += 1
            print(f"FAIL {title}\n     {problem}")
        else:
            print(f"PASS {title}")
    print(json.dumps({"checks": len(CHECKS), "failed": failures}, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
