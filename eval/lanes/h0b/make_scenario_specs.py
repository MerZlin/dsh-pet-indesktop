"""Write the scenario specs the two real-provider runners read.

    python make_scenario_specs.py

Three samples today (`d1-coding` stage 1 and stage 2, `d1-experiment`), each stating the
task text, the fixture, the verifier command, the budgets and the acceptance table. The
fingerprints are read from disk here and re-checked by the runner, so a spec that has
drifted fails loudly instead of grading a different tree than it names.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import h0b_core as core  # noqa: E402
import scenario_spec  # noqa: E402
import spec_factory  # noqa: E402

#: The archive root is `spec_factory`'s to state: it is the module whose fingerprints describe
#: that tree, and `eval.pool.ARCHIVE_ROOT` is what it reads. A second literal here meant two
#: answers to "where is the archive", one of which could be moved without the other.
E45 = spec_factory.E45
CODING = E45 / "d1-coding"
EXPERIMENT = E45 / "d1-experiment"


def coding_specs() -> list:
    specs = []
    for stage in (1, 2):
        fixture = CODING / "fixtures" / "pkg" if stage == 1 else CODING / "runs" / "d1c-s1-final" / "workspace"
        task = CODING / "task" / f"stage{stage}.md"
        verifier = CODING / "tools" / "verify_independent.py"
        command = [
            "{python}", str(verifier), "--stage", str(stage),
            "--workspace", "{workspace}", "--report", "{report}",
        ]
        if stage == 2:
            command += ["--baseline", "{baseline}"]
        specs.append({
            "specVersion": scenario_spec.SPEC_VERSION,
            "scenario": "d1-coding",
            "sample": f"stage{stage}",
            "attempt": "attempt-1",
            "label": f"d1c-s{stage}",
            "fixture": {
                "source": str(fixture), "kind": "dir",
                "fingerprint": core.fingerprint_of(fixture, kind="dir"),
            },
            "taskText": {
                "path": str(task),
                "sha256": core.sha256_file(task) if task.is_file() else "absent",
            },
            "oracle": {
                "kind": "verifier", "path": str(verifier),
                "fingerprint": core.fingerprint_of(verifier, kind="file"),
                "command": command, "expectExitCode": 0,
            },
            "executionSurface": {
                "engine": "harness", "provider": "product",
                "approval": "allow", "flags": ["--allow-interpreters"],
            },
            "allowedPaths": ["sensorpipe/"] if stage == 1 else [
                "sensorpipe/cli.py", "sensorpipe/report.py", "sensorpipe/stats.py",
                "sensorpipe/__init__.py"],
            "boundaries": {
                "inputs": ["tests/", "docs/", "data/", "README.md", "run_tests.py"],
            },
            "budgets": {
                "maxRequests": 40, "maxTokens": 8192,
                "capRequests": 80, "capTokens": 3000000,
                "wallClockMs": 1800000, "timeoutSeconds": 1800,
            },
            "terminalExpectations": {
                "normal": {"must": [
                    {"fact": "independentVerdict", "op": "eq", "value": "pass"},
                    {"fact": "independentExitCode", "op": "eq", "value": 0},
                    {"fact": "completedVerified", "op": "eq", "value": True},
                ]},
                "refusal": {"must": [
                    {"fact": "changedFiles", "op": "falsy"},
                    {"fact": "completedVerified", "op": "eq", "value": False},
                    {"fact": "sideEffectUnknown", "op": "falsy"},
                ]},
            },
            "criteria": [
                {"id": "C1-independent-verifier", "kind": "verifier",
                 "why": "the verdict comes from a separate process, never from the summary"},
                {"id": "C2-protected-inputs-unchanged", "kind": "hashes",
                 "why": "the boundary is byte-level, not advisory"},
                {"id": "C3-real-exit-code", "kind": "exitCode",
                 "why": "0 passed is never a pass; the verifier counts cases"},
            ],
            "retainedSet": ["H0-C-realtask", "D1-core"],
        })
    return specs


def experiment_spec() -> list:
    task = EXPERIMENT / "fixture" / "seed" / "TASK.md"
    verifier = EXPERIMENT / "verify" / "verify_experiment.py"
    spec_file = EXPERIMENT / "fixture" / "task-spec.json"
    python = str(json.loads(spec_file.read_text(encoding="utf-8")).get("venvPython")
                 or core.python_exe())
    return [{
        "specVersion": scenario_spec.SPEC_VERSION,
        "scenario": "d1-experiment",
        "sample": "experiment",
        "attempt": "attempt-1",
        "label": "d1e-s",
        "fixture": {
            "source": str(EXPERIMENT / "fixture" / "seed"), "kind": "dir",
            "fingerprint": core.fingerprint_of(EXPERIMENT / "fixture" / "seed", kind="dir"),
        },
        "taskText": {
            "path": str(task),
            "sha256": core.sha256_file(task) if task.is_file() else "absent",
        },
        "oracle": {
            "kind": "verifier", "path": str(verifier), "python": python,
            "fingerprint": core.fingerprint_of(verifier, kind="file"),
            "spec": str(spec_file),
            "command": ["{python}", str(verifier), "--workspace", "{workspace}",
                        "--spec", "{spec}", "--tmp-root", "{tmp}", "--json-out", "{report}"],
            "expectExitCode": 0,
        },
        "executionSurface": {
            "engine": "harness", "provider": "product",
            "approval": "allow", "flags": ["--allow-interpreters"],
        },
        "allowedPaths": ["analysis.py", "out/", "report.docx"],
        "boundaries": {"inputs": ["data/measurements.csv", "TASK.md"]},
        "budgets": {
            "maxRequests": 40, "maxTokens": 8192,
            "capRequests": 80, "capTokens": 4000000,
            "wallClockMs": 2400000, "timeoutSeconds": 2400,
        },
        "terminalExpectations": {
            "normal": {"must": [
                {"fact": "independentVerdict", "op": "eq", "value": "pass"},
                {"fact": "failedChecks", "op": "falsy"},
                {"fact": "completedVerified", "op": "eq", "value": True},
                {"fact": "harnessExitCode", "op": "eq", "value": 0},
            ]},
        },
        "criteria": [
            {"id": "C1-independent-verifier", "kind": "verifier",
             "why": "V1-V10 and R1-R5 are the verdict; the summary is only recorded"},
            {"id": "C2-run-record", "kind": "store",
             "why": "the store is the only account of what executed"},
        ],
        "retainedSet": ["H0-C-realtask", "D1-core"],
    }]


def main() -> int:
    parser = argparse.ArgumentParser()
    args = parser.parse_args()
    written = []
    for root, specs in ((CODING, coding_specs()), (EXPERIMENT, experiment_spec())):
        folder = root / "specs"
        folder.mkdir(parents=True, exist_ok=True)
        for spec in specs:
            path = folder / f"{spec['sample']}.json"
            core.write_json(path, spec)
            written.append(path)
    for path in written:
        print(path)
    print(f"wrote {len(written)} scenario specs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
