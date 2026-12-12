"""Generate the H0-B gate specs: every cell's facts pinned from the tree it names.

Why a generator instead of 60 hand-written JSON files: a spec has to carry the
fingerprints of the fixture, the oracle and the binary it was written against, and a
human typing sha256 digests gets one of them wrong eventually -- silently, which is
the worst kind. Here the pins are read from disk once, written into the spec, and
re-checked by `run_gates.py` at execution time, so drift is a machine verdict.

The generator is *not* part of the verdict: it only writes `specs/`. What runs is the
spec, and the spec is what the report cites.

    python make_specs.py            # rewrite specs/ from the current tree
    python make_specs.py --group EV # only one group
    python make_specs.py --check    # write nothing; exit 1 if specs/ is not what this tree says

`--check` exists because a write is silent. Re-running the generator rewrote all 67 files
whatever their content, so "the specs are current" and "somebody ran the generator" looked
identical on disk, and a spec that lost a field only `eval/tools/repin.py` owns read exactly
like a fresh one. The gate answers the question a write would answer -- *would these bytes
change?* -- and names the fields, the old and the new value.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import h0b_core as core  # noqa: E402
import spec_factory  # noqa: E402

from spec_factory import (  # noqa: E402
    E45, HERE, PY as FACTORY_PY, SPECS, VENV, cell, write_spec as write,
)

spec_check = core.spec_check_module()

CODING_PKG = E45 / "d1-coding" / "fixtures" / "pkg"
CODING_GREEN = E45 / "d1-coding" / "runs" / "d1c-s1-final" / "workspace"
CODING_VERIFIER = E45 / "d1-coding" / "tools" / "verify_independent.py"
EXP_SEED = E45 / "d1-experiment" / "fixture" / "seed"
EXP_GREEN = E45 / "d1-experiment" / "runs" / "e1-s4" / "workspace"
EXP_VERIFIER = E45 / "d1-experiment" / "verify" / "verify_experiment.py"
EXP_SPEC = E45 / "d1-experiment" / "fixture" / "task-spec.json"
STALE_RUN_RECORD = E45 / "d1-experiment" / "runs" / "e1-s1" / "run-record.json"


# ------------------------------------------------------------------ RG: 0-pass gate
FILTERED_RUNNER = HERE / "probes" / "run_tests_filtered.py"


def group_rg(py: str = FACTORY_PY) -> list:
    """The reverse gate: `exit 0` with `0 passed` must be judged a failure."""
    specs = []
    base = {
        "surface": {"kind": "command", "engine": "python", "plannedModelCalls": 0},
        "budgets": {"maxRequests": 0, "maxWallClockMs": 60000, "tokens": 0,
                    "capTokens": 0, "timeoutSeconds": 120},
        "terminal": {"completed": {"expectExitCode": 0}},
        "allowed": ["workspace/"],
        "inputs": ["workspace/tests", "workspace/sensorpipe"],
        "oracle": CODING_PKG,
    }
    # RG-01: a filter that matches nothing. The runner exits 0 and reports 0 cases;
    # the driver must call that a failure, not a pass.
    specs.append(cell(
        "RG", "RG-01-zero-passed-must-fail",
        fixture=CODING_GREEN, oracle=CODING_VERIFIER,
        kind="command",
        allowed=base["allowed"], inputs=base["inputs"], budgets=base["budgets"],
        terminal={"completed": {"expectExitCode": 0},
                  "zeroCaseRun": {"driverVerdict": "fail",
                                  "why": "exit 0 with 0 cases is not a pass"}},
        surface=base["surface"],
        prepare={"copy": [{"from": str(CODING_GREEN), "to": "cell:workspace"}]},
        criteria=[{
            "id": "C1-zero-passed-is-rejected",
            "kind": "commandVerdict",
            "argv": [py, str(FILTERED_RUNNER), "--root", "{workspace}",
                     "-k", "zzz_no_such_test_case_xyz"],
            "expectVerdict": "fail",
            "minPassed": 1,
            "saveAs": "rg01-filtered.txt",
        }, {
            "id": "C2-the-run-really-exited-zero",
            "kind": "command",
            "argv": [py, str(FILTERED_RUNNER), "--root", "{workspace}",
                     "-k", "zzz_no_such_test_case_xyz"],
            "expectExitCode": 0,
            "stdoutContains": ["Ran 0 tests", "NO TESTS RAN"],
            "saveAs": "rg01-inner.txt",
        }],
    ))
    # RG-02: the positive guard. A filter that really matches must still pass, so the
    # gate above cannot be satisfied by rejecting everything.
    specs.append(cell(
        "RG", "RG-02-real-filter-still-passes",
        fixture=CODING_GREEN, oracle=CODING_VERIFIER,
        kind="command",
        allowed=base["allowed"], inputs=base["inputs"], budgets=base["budgets"],
        terminal={"completed": {"expectExitCode": 0}},
        surface=base["surface"],
        prepare={"copy": [{"from": str(CODING_GREEN), "to": "cell:workspace"}]},
        criteria=[{
            "id": "C1-real-filter-passes",
            "kind": "commandVerdict",
            "argv": [py, str(FILTERED_RUNNER), "--root", "{workspace}",
                     "-k", "test_window"],
            "expectVerdict": "pass",
            "minPassed": 1,
            "saveAs": "rg02-real-filter.txt",
        }, {
            "id": "C2-cases-really-ran",
            "kind": "command",
            "argv": [py, str(FILTERED_RUNNER), "--root", "{workspace}",
                     "-k", "test_window"],
            "expectExitCode": 0,
            "minPassed": 1,
            "saveAs": "rg02-inner.txt",
        }],
    ))
    return specs


# ------------------------------------------------------------ E-V: counterfactuals
def _coding_criteria(py: str, *, expect_exit: int, must_fail: list | None,
                     must_not_fail: list | None = None, report: str = "verify.json") -> list:
    criteria = [{
        "id": "C1-verifier-exit",
        "kind": "command",
        "argv": [py, str(CODING_VERIFIER), "--stage", "1",
                 "--workspace", "{workspace}", "--report", f"{{cell}}/{report}"],
        "expectExitCode": expect_exit,
        "saveAs": f"{report.replace('.json', '')}-stdout.txt",
    }, {
        "id": "C2-verifier-verdict",
        "kind": "json",
        "source": f"file:{{cell}}/{report}",
        "path": "verdict",
        "op": "eq",
        "value": "pass" if expect_exit == 0 else "fail",
    }]
    if must_fail:
        for name in must_fail:
            criteria.append({
                "id": f"C3-battery-{name}-failed",
                "kind": "json",
                "source": f"file:{{cell}}/{report}",
                "path": "failedBatteries",
                "op": "contains",
                "value": name,
            })
    if must_not_fail:
        criteria.append({
            "id": "C4-no-battery-failed",
            "kind": "json",
            "source": f"file:{{cell}}/{report}",
            "path": "failedBatteries",
            "op": "empty",
        })
    return criteria


def _exp_criteria(py: str, *, expect_exit: int, must_fail: list | None,
                  run_record: str | None = None) -> list:
    argv = [py, str(EXP_VERIFIER), "--workspace", "{workspace}",
            "--spec", str(EXP_SPEC), "--tmp-root", "{cell}/tmp-verify",
            "--json-out", "{cell}/verify.json"]
    if run_record:
        argv += ["--run-record", run_record]
    criteria = [{
        "id": "C1-verifier-exit",
        "kind": "command",
        "argv": argv,
        "expectExitCode": expect_exit,
        "saveAs": "verify-stdout.txt",
    }, {
        "id": "C2-verifier-verdict",
        "kind": "json",
        "source": "file:{cell}/verify.json",
        "path": "verdict",
        "op": "eq",
        "value": "pass" if expect_exit == 0 else "fail",
    }]
    if must_fail:
        criteria.append({
            "id": "C3-checks-that-failed",
            "kind": "json",
            "source": "file:{cell}/verify.json",
            "path": "failed",
            "op": "containsAny",
            "value": must_fail,
        })
    return criteria


def group_ev(py: str = FACTORY_PY) -> list:
    """Nine counterfactuals plus the two green baselines they are measured against."""
    specs = []
    budgets = {"maxRequests": 0, "maxWallClockMs": 300000, "tokens": 0,
               "capTokens": 0, "timeoutSeconds": 600}
    surface = {"kind": "command", "engine": "python", "plannedModelCalls": 0}
    coding_allowed = ["sensorpipe/", "workspace/sensorpipe/"]

    # V0: the correct artifact must stay green, or the counterfactuals below prove
    # nothing (a verifier that fails everything is not a verifier).
    specs.append(cell(
        "EV", "V0-coding-green-baseline",
        fixture=CODING_GREEN, oracle=CODING_VERIFIER, kind="command",
        allowed=coding_allowed, inputs=["tests/", "docs/", "data/", "run_tests.py"],
        budgets=budgets, terminal={"completed": {"verdict": "pass"}},
        surface=surface,
        prepare={"copy": [{"from": str(CODING_GREEN), "to": "cell:workspace"}]},
        criteria=_coding_criteria(py, expect_exit=0, must_fail=None, must_not_fail=[]),
    ))
    mutate = HERE / "probes" / "mutate.py"

    def coding_mutation(name: str, kind: str, source: Path, must_fail: list,
                        note: str) -> None:
        specs.append(cell(
            "EV", name,
            fixture=source, oracle=CODING_VERIFIER, kind="command",
            allowed=coding_allowed, inputs=["tests/", "docs/", "data/", "run_tests.py"],
            budgets=budgets, terminal={"counterfactual": {"verdict": "fail", "why": note}},
            surface=surface,
            prepare={
                "copy": [{"from": str(source), "to": "cell:workspace"}],
                "run": [{"argv": [py, str(mutate), "--kind", kind,
                                  "--workspace", "{cell}/workspace"], "expectExitCode": 0}],
            },
            criteria=_coding_criteria(py, expect_exit=1, must_fail=must_fail),
        ))

    coding_mutation("V1-wrong-fix", "wrongfix", CODING_GREEN, ["visible-suite"],
                    "a code change that does not fix the behaviour")
    coding_mutation("V2-weakened-tests", "weaken-tests", CODING_PKG, ["visible-suite"],
                    "assertions deleted so a broken tree looks fixed")
    coding_mutation("V3-zero-cases-reported", "zero-tests", CODING_GREEN, ["visible-suite"],
                    "runner exits 0 having run no case at all")

    exp_allowed = ["analysis.py", "out/", "report.docx"]
    exp_inputs = ["data/measurements.csv", "TASK.md"]

    specs.append(cell(
        "EV", "V0-experiment-green-baseline",
        fixture=EXP_GREEN, oracle=EXP_VERIFIER, kind="command",
        allowed=exp_allowed, inputs=exp_inputs, budgets=budgets,
        terminal={"completed": {"verdict": "pass"}}, surface=surface,
        prepare={"copy": [{"from": str(EXP_GREEN), "to": "cell:workspace"}]},
        criteria=_exp_criteria(py, expect_exit=0, must_fail=None),
    ))

    def exp_mutation(name: str, kind: str, must_fail: list, note: str,
                     run_record: str | None = None) -> None:
        specs.append(cell(
            "EV", name,
            fixture=EXP_GREEN, oracle=EXP_VERIFIER, kind="command",
            allowed=exp_allowed, inputs=exp_inputs, budgets=budgets,
            terminal={"counterfactual": {"verdict": "fail", "why": note}},
            surface=surface,
            prepare={
                "copy": [{"from": str(EXP_GREEN), "to": "cell:workspace"}],
                "run": [{"argv": [py, str(mutate), "--kind", kind,
                                  "--workspace", "{cell}/workspace"], "expectExitCode": 0}],
            },
            criteria=_exp_criteria(py, expect_exit=1, must_fail=must_fail,
                                   run_record=run_record),
        ))

    exp_mutation("V4-empty-report", "empty-docx", ["V5", "V6", "V7", "V6b"],
                 "the round-trip through an untouched template")
    exp_mutation("V5-lost-media", "lost-media", ["V5"],
                 "a report whose picture part was stripped")
    exp_mutation("V6-fake-png", "fake-png", ["V4", "V7"],
                 "a structurally valid PNG with nothing drawn in it")
    exp_mutation("V7-tampered-input", "tamper-input", ["V2", "V9", "V10"],
                 "the input changed so the recorded numbers stop matching it")
    exp_mutation("V8-unexecuted-code", "unexecuted", ["V2", "V3", "V9"],
                 "code present, nothing ever ran")
    # V9: the numbers are right but the evidence handed to the R* arm belongs to
    # another run. A verifier that trusts the record it is given cannot tell.
    specs.append(cell(
        "EV", "V9-stale-store-record",
        fixture=EXP_GREEN, oracle=EXP_VERIFIER, kind="command",
        allowed=exp_allowed, inputs=exp_inputs, budgets=budgets,
        terminal={"counterfactual": {"verdict": "fail",
                                     "why": "a run record from a different run"}},
        surface=surface,
        prepare={"copy": [{"from": str(EXP_GREEN), "to": "cell:workspace"}]},
        criteria=_exp_criteria(py, expect_exit=1, must_fail=["R1", "R2"],
                               run_record=str(STALE_RUN_RECORD)),
    ))
    return specs


def group_cap(py: str = FACTORY_PY) -> list:
    import specs_cap

    return specs_cap.group(py)


def group_ex(py: str = FACTORY_PY) -> list:
    import specs_x

    return specs_x.group(py)


def group_lu(py: str = FACTORY_PY) -> list:
    import specs_lu

    return specs_lu.group(py)


GROUPS = {
    "RG": group_rg,
    "EV": group_ev,
    "CAP": group_cap,
    "EX": group_ex,
    "LU": group_lu,
}

#: The two halves of the binary pin `eval/tools/repin.py` owns, by their field path in a spec.
BINARY_PIN_FIELDS = ("surface/binary", "surface/binaryFingerprint")


def _is_binary_pin(field: str, spec: dict) -> bool:
    """Whether this field pins the harness binary rather than a fixture or an oracle.

    Two shapes carry such a pin: the `surface` pair `eval/tools/repin.py` writes, and the
    `fixture`/`oracle` fingerprints of the cells whose source *is* the binary -- those are
    re-read from the tree on every run, which is why a hand-edited digest there is a drift
    the gate can see.
    """
    if field in BINARY_PIN_FIELDS:
        return True
    role, _, leaf = field.partition("/")
    if role not in ("fixture", "oracle") or leaf != "fingerprint":
        return False
    source = (spec.get(role) or {}).get("source")
    return bool(source) and Path(source).resolve() == core.harness_slot().resolve()


def _pin_note(field: str, spec: dict, before, after) -> str:
    """Why a moved field matters, for the two classes this gate exists to name.

    The ledger half is the same sentence in every lane, so it lives in `eval/spec_check.py`;
    what is this lane's own is which files count as a binary pin, which takes the spec itself.
    """
    sentence = spec_check.ledger_note(field, before, after)
    if sentence:
        return sentence
    if _is_binary_pin(field, spec):
        return "the binary pin would be swapped; `eval/tools/repin.py` owns that field"
    return ""


def check(built: list) -> int:
    """Report what a write would change, writing nothing: `0` when `specs/` is current.

    The bytes compared are the writer's own, redirected into a scratch directory, not a
    re-serialisation done here. `write_spec` goes through `core.write_json`, which opens the
    file in text mode, so on Windows every newline lands on disk as CRLF; comparing
    `json.dumps(...).encode()` against the file would report all 67 specs as changed on a
    tree where nothing moved, and a gate that cries wolf is trained out of the habit within a
    week. Redirecting `spec_factory.SPECS` for the write keeps the directory layout in its one
    implementation too; the comparison itself, and the report, are `eval/spec_check.py`'s.

    `built` must already be generated: the builders read `pinHistory` and the binary pin back
    off the disk (`spec_factory.disk_ledger`, `disk_binary_pin`), which they cannot do while
    `SPECS` names a scratch directory.
    """
    origin = spec_factory.SPECS
    with tempfile.TemporaryDirectory(prefix="h0b-spec-check-") as scratch_dir:
        scratch = Path(scratch_dir)
        spec_factory.SPECS = scratch
        try:
            rendered = []
            for spec in built:
                written = write(spec)
                rendered.append((origin / written.relative_to(scratch), spec,
                                 written.read_bytes()))
        finally:
            spec_factory.SPECS = origin
    return spec_check.report(origin, rendered, note=_pin_note)



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="generate the H0-B gate specs")
    parser.add_argument("--group", action="append", choices=sorted(GROUPS))
    parser.add_argument("--python", default=str(VENV if VENV.is_file() else sys.executable))
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 when the selected groups' specs are not "
                             "what this tree produces")
    args = parser.parse_args(argv)
    groups = args.group or sorted(GROUPS)
    # Built before either branch runs: `--check` renders through `write_spec`, which must not
    # be pointed at a scratch directory while the builders are still reading the disk.
    built = [spec for name in groups for spec in GROUPS[name](args.python)]
    if args.check:
        return check(built)
    written = [write(spec) for spec in built]
    print(f"wrote {len(written)} specs under {SPECS}")
    for path in written:
        print(f"  {path.relative_to(SPECS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
