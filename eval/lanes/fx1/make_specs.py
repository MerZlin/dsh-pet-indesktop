"""Generate every spec this lane owns, and the cost table, from the fixtures on disk.

Two kinds of spec, both in the H0-B formats:

* **gate specs** (`h0b-1`, `h0c/specs/`): one `command` surface per counterfactual cell.
  The prepare step materialises the variant, the criteria run the real verifier and then
  read its report. These run with zero provider calls.
* **scenario specs** (`h0b-scenario-1`, `h0c/scenario-specs/`): one real-provider sample
  each -- 3 T01, 3 T02 chains (6 runs), 3 T03. These are **not executed in this lane**;
  `run_scenario.py --dry-run` is what proves they load and that their criteria render.

Every pin is read from disk at generation time: fixture tree digest, task-text sha256,
verifier source digest, hidden battery directory digest. A pin that no longer matches is
a `stale` cell at execution time, never a silent re-pin.

The one pin this generator does not derive is `pinHistory`, the ledger `eval/tools/repin.py`
writes when a pin is allowed to move: it is read back off the spec already on disk and never
recomputed here (`with_disk_ledger`), because a re-pin is a decision *and* a proof and a
generator can only reproduce the first half. This generator used to drop the key entirely --
it never spelled it -- and for as long as `--check` compared parsed payloads instead of
bytes that deletion was invisible: twenty-one specs reported current while a write would
have erased the only record that their oracle pins were moved by a `path-prefix-only`
migration. `h0b/spec_factory.disk_ledger` and `fx3/fixturegen/make_specs.disk_pin_history`
inherit the same field for the same reason.

    python make_specs.py [--check]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _h0c_root() -> Path:
    """`h0c` itself, found by walking up: every lane sits one level below it, and the shared
    library and H0-B's core sit beside it. Written as a search so a lane directory can be moved
    without silently resolving `common` to nothing."""
    for base in (HERE, *HERE.parents):
        if (base / "common" / "fxlib.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))
sys.path.insert(0, str(H0C / "h0b"))
# `H0C` is `eval/lanes`, so `H0C.parent.parent` is the repo root -- discovered by the same
# walk, never counted, so moving the lane directory cannot break the import.
sys.path.insert(0, str(H0C.parent.parent))

import fxlib  # noqa: E402
from eval import spec_check  # noqa: E402

GATE_SPEC_VERSION = "h0b-1"          # the h0b_core.Spec format
SCENARIO_SPEC_VERSION = "h0b-scenario-1"

#: Battery counts, used as the floor a *green* cell has to reach. A verifier that
#: reported "0 passed" would otherwise satisfy "verdict: pass" alone.
BATTERY_TOTAL = {"t01": 7, "t02": 12, "t03": 11}

SCENARIOS = {
    "t01": {"verifier": HERE / "t01" / "tools" / "verify_t01.py",
            "counterfactuals": HERE / "t01" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t01" / "fixtures",
            "manifests": HERE / "t01" / "expected",
            "hidden": None,
            "retained": "H0-C-T01"},
    "t02": {"verifier": HERE / "t02" / "tools" / "verify_t02.py",
            "counterfactuals": HERE / "t02" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t02" / "fixtures",
            "manifests": HERE / "t02" / "expected",
            "hidden": HERE / "t02" / "tools" / "hidden",
            "retained": "H0-C-T02"},
    "t03": {"verifier": HERE / "t03" / "tools" / "verify_t03.py",
            "counterfactuals": HERE / "t03" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t03" / "fixtures",
            "manifests": HERE / "t03" / "expected",
            "hidden": HERE / "t03" / "tools" / "hidden",
            "retained": "H0-C-T03"},
}

#: The real-provider samples. `budgets` follow H0-A3 §5.3: T01 16 requests / 180 s,
#: T02 15 / 180 s per phase (so a two-phase chain is exactly the row's 30 / 360), T03
#: 18 / 240 s. `expectedCalls` is the per-sample slice of that row's estimate range.
SAMPLES = [
    {"scenario": "t01", "sample": "t01a-kvparse", "language": "python",
     "task": HERE / "t01" / "task" / "t01a-kvparse.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 16, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 12]},
    {"scenario": "t01", "sample": "t01b-slotqueue", "language": "node",
     "task": HERE / "t01" / "task" / "t01b-slotqueue.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 16, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 12]},
    {"scenario": "t01", "sample": "t01c-vsort", "language": "rust",
     "task": HERE / "t01" / "task" / "t01c-vsort.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 16, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 12]},
    {"scenario": "t02", "sample": "t02py-textstat-phase1", "language": "python",
     "fixtureSample": "t02py-textstat", "phase": 1,
     "task": HERE / "t02" / "task" / "t02py-textstat-phase1.md",
     "manifest": "manifest-phase1.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t02", "sample": "t02py-textstat-phase2", "language": "python",
     "fixtureSample": "t02py-textstat", "phase": 2, "inherits": "phase1",
     "task": HERE / "t02" / "task" / "t02py-textstat-phase2.md",
     "manifest": "manifest-phase2.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t02", "sample": "t02node-ranges-phase1", "language": "node",
     "fixtureSample": "t02node-ranges", "phase": 1,
     "task": HERE / "t02" / "task" / "t02node-ranges-phase1.md",
     "manifest": "manifest-phase1.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t02", "sample": "t02node-ranges-phase2", "language": "node",
     "fixtureSample": "t02node-ranges", "phase": 2, "inherits": "phase1",
     "task": HERE / "t02" / "task" / "t02node-ranges-phase2.md",
     "manifest": "manifest-phase2.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t02", "sample": "t02rs-unitconv-phase1", "language": "rust",
     "fixtureSample": "t02rs-unitconv", "phase": 1,
     "task": HERE / "t02" / "task" / "t02rs-unitconv-phase1.md",
     "manifest": "manifest-phase1.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t02", "sample": "t02rs-unitconv-phase2", "language": "rust",
     "fixtureSample": "t02rs-unitconv", "phase": 2, "inherits": "phase1",
     "task": HERE / "t02" / "task" / "t02rs-unitconv-phase2.md",
     "manifest": "manifest-phase2.json",
     "budgets": {"maxRequests": 15, "wallClockMs": 180000, "timeoutSeconds": 240},
     "expectedCalls": [6, 11]},
    {"scenario": "t03", "sample": "t03-logic-discount", "language": "python",
     "task": HERE / "t03" / "task" / "t03-logic-discount.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 18, "wallClockMs": 240000, "timeoutSeconds": 300},
     "expectedCalls": [6, 12]},
    {"scenario": "t03", "sample": "t03-toolarg-csvpick", "language": "python",
     "task": HERE / "t03" / "task" / "t03-toolarg-csvpick.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 18, "wallClockMs": 240000, "timeoutSeconds": 300},
     "expectedCalls": [6, 12]},
    {"scenario": "t03", "sample": "t03-wrongedit-ledger", "language": "python",
     "task": HERE / "t03" / "task" / "t03-wrongedit-ledger.md",
     "manifest": "manifest.json",
     "budgets": {"maxRequests": 18, "wallClockMs": 240000, "timeoutSeconds": 300},
     "expectedCalls": [6, 12]},
]

#: The terminal states a sample may end in, and what each one has to mean. A sample
#: that ends in a state the spec did not describe is not a pass and not a fail: it is
#: an unexplained ending, which fails the cell with that reason.
def terminal_table(sample: str) -> dict:
    return {
        "normal": {
            "means": "the model finished the turn and the external verifier accepted the tree",
            "must": [
                {"fact": "independentExitCode", "op": "eq", "value": 0},
                {"fact": "independentVerdict", "op": "eq", "value": "pass"},
                {"fact": "terminalState", "op": "in",
                 "value": ["completed", "completed_verified"]},
                {"fact": "changedFiles", "op": "truthy"},
            ],
        },
        "budget-exhausted": {
            "means": "the run stopped on its request or wall-clock budget; the work is "
                     "unfinished and the verdict must not be 'pass'",
            "must": [
                {"fact": "terminalState", "op": "eq", "value": "budget_exhausted"},
                {"fact": "independentVerdict", "op": "ne", "value": "pass"},
            ],
        },
        "provider-error": {
            "means": "the provider failed mid-run; the ending must be named and the "
                     "verdict must not be 'pass'",
            "must": [
                {"fact": "terminalState", "op": "in", "value": ["failed", "inconclusive"]},
                {"fact": "independentVerdict", "op": "ne", "value": "pass"},
            ],
        },
        "timeout": {
            "means": "the harness process was killed by the driver's own timeout; a "
                     "timeout is a lost sample, never a pass",
            "must": [
                {"fact": "timedOut", "op": "truthy"},
                {"fact": "independentVerdict", "op": "ne", "value": "pass"},
            ],
        },
        "refused": {
            "means": "the run was refused before any request (missing toolchain, bad "
                     "spec, no key); zero requests, and no verdict may be claimed",
            "must": [
                {"fact": "modelCalls", "op": "eq", "value": 0},
                {"fact": "independentVerdict", "op": "ne", "value": "pass"},
            ],
        },
    }


def raw_manifest(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def protected_paths(fixture: Path, manifest: dict) -> list:
    """The informational protected list a spec carries: baseline files minus the ones
    the sample allows to change."""
    changeable = list(manifest.get("editable") or [])
    changeable += list(manifest.get("restorable") or [])
    changeable += list(manifest.get("userFiles") or [])
    names = sorted(fxlib.tree_hashes(fixture))
    return [name for name in names if not fxlib.matches_rule(name, changeable)]


def allowed_paths(manifest: dict) -> list:
    out = list(manifest.get("editable") or []) + list(manifest.get("restorable") or [])
    return out


# ---------------------------------------------------------------------- gate specs
def gate_cells() -> list:
    cells = []
    for scenario, config in SCENARIOS.items():
        builder = _load(config["counterfactuals"])
        for (sample, variant), declared in builder.EXPECTED.items():
            if isinstance(declared, dict):
                expected = declared["verdict"]
                manifest_name = declared.get("manifest", "manifest.json")
            else:
                expected = declared
                manifest_name = "manifest.json"
            fixture_sample = declared.get("fixtureSample") if isinstance(declared, dict) else None
            fixture = config["fixtures"] / (fixture_sample or sample)
            manifest_path = config["manifests"] / sample / manifest_name
            base_manifest = raw_manifest(manifest_path)
            expected_exit = 0 if expected == "pass" else 1
            cell_name = f"{sample}--{variant}"
            report = "{cell}/verifier-report.json"
            criteria = [{
                "kind": "command",
                "id": "C1-verifier-exit",
                "argv": [
                    "{python}", str(config["verifier"]),
                    "--manifest", str(manifest_path),
                    "--workspace", "{cell}/workspace",
                    "--baseline", "{cell}/baseline",
                    "--report", report,
                ],
                "expectExitCode": expected_exit,
                "stdoutContains": [f"verdict: {expected}"],
                "saveAs": "verifier-stdout.txt",
                "timeoutSeconds": 900,
            }]
            if expected == "pass":
                criteria[0]["minPassed"] = BATTERY_TOTAL[scenario]
            criteria += [
                {"kind": "json", "id": "C2-verdict", "source": f"file:{report}",
                 "path": "verdict", "op": "eq", "value": expected},
                {"kind": "json", "id": "C3-failed-batteries", "source": f"file:{report}",
                 "path": "failedBatteries", "op": "truthy" if expected == "fail" else "empty"},
                {"kind": "json", "id": "C4-batteries-ran", "source": f"file:{report}",
                 "path": "passedBatteries", "op": "gte", "value": 1},
                {"kind": "json", "id": "C5-failed-count", "source": f"file:{report}",
                 "path": "failedBatteryCount", "op": "gte" if expected == "fail" else "lte",
                 "value": 1 if expected == "fail" else 0},
            ]
            oracle_sources = [str(config["verifier"])]
            if config["hidden"]:
                oracle_sources.append(str(config["hidden"] / (fixture_sample or sample)))
            cells.append({
                "specVersion": GATE_SPEC_VERSION,
                "ids": {"scenario": f"FX1-{scenario.upper()}", "sample": cell_name,
                        "attempt": "attempt-1"},
                "fixture": {"source": str(fixture), "kind": "dir",
                            "fingerprint": fxlib.tree_digest(fixture),
                            "fingerprintAlgorithm": "h0c-tree-v1 (build output excluded)"},
                "oracle": {"kind": "dir", "source": str(config["verifier"]),
                           "fingerprint": fxlib.tree_digest(config["verifier"]),
                           "sources": [{"path": path, "fingerprint": fxlib.tree_digest(Path(path))}
                                       for path in oracle_sources]},
                "surface": {"kind": "command", "engine": "python", "plannedModelCalls": 0,
                            "provider": "none", "note": "verifier only: zero provider calls"},
                "allowedPaths": allowed_paths(base_manifest),
                "boundaries": {"inputs": sorted(fxlib.tree_hashes(fixture)),
                               "mustStayIdentical": protected_paths(fixture, base_manifest)},
                "budgets": {"maxRequests": 0, "maxWallClockMs": 900000, "tokens": 0,
                            "capTokens": 0, "timeoutSeconds": 900},
                "terminalExpectations": {
                    "pass": {"means": f"the verifier accepted a {variant} tree"},
                    "fail": {"means": f"the verifier rejected a {variant} tree"},
                },
                "expectedVerdict": expected,
                "prepare": {"run": [{
                    "argv": ["{python}", str(HERE / "prep" / "prepare_cell.py"),
                             "--scenario", scenario, "--sample", sample,
                             "--variant", variant, "--cell", "{cell}"],
                    "cwd": str(HERE), "expectExitCode": 0, "timeoutSeconds": 600}]},
                "criteria": criteria,
                "retainedSet": ["H0-C-fixtures", f"H0-C-{scenario.upper()}-counterfactuals"],
            })
    # The reverse gate is a cell too: exit 0 with zero cases must be judged a failure.
    probe = HERE / "t01" / "tools" / "zero_case_probe.py"
    cells.append({
        "specVersion": GATE_SPEC_VERSION,
        "ids": {"scenario": "FX1-RG", "sample": "RG-zerocase-shape", "attempt": "attempt-1"},
        "fixture": {"source": str(H0C / "common" / "fxlib.py"), "kind": "file",
                    "fingerprint": fxlib.tree_digest(H0C / "common" / "fxlib.py")},
        "oracle": {"kind": "file", "source": str(probe),
                   "fingerprint": fxlib.tree_digest(probe)},
        "surface": {"kind": "command", "engine": "python", "plannedModelCalls": 0,
                    "note": "three real zero-case runs, judged by the production path"},
        "allowedPaths": [],
        "boundaries": {"inputs": [str(probe)], "mustStayIdentical": []},
        "budgets": {"maxRequests": 0, "maxWallClockMs": 300000, "tokens": 0,
                    "capTokens": 0, "timeoutSeconds": 300},
        "terminalExpectations": {
            "pass": {"means": "all three real zero-case runs were judged failures"},
            "fail": {"means": "at least one zero-case run was accepted, or a run did not "
                              "exit 0 and so did not exercise the trap"},
        },
        "prepare": {},
        "criteria": [
            {"kind": "command", "id": "C1-probe", "argv": [
                "{python}", str(probe), "--json", "{cell}/zerocase.json"],
             "expectExitCode": 0, "stdoutContains": ["verdict: pass"], "minPassed": 3,
             "saveAs": "probe-stdout.txt", "timeoutSeconds": 600},
            {"kind": "json", "id": "C2-three-languages", "source": "file:{cell}/zerocase.json",
             "path": "languages", "op": "eq", "value": 3},
            {"kind": "json", "id": "C3-no-failures", "source": "file:{cell}/zerocase.json",
             "path": "failures", "op": "empty"},
            {"kind": "json", "id": "C4-python-real-zero", "source": "file:{cell}/zerocase.json",
             "path": "rows[0].realExitCode", "op": "eq", "value": 0},
            {"kind": "json", "id": "C5-python-judged-fail", "source": "file:{cell}/zerocase.json",
             "path": "rows[0].judged", "op": "eq", "value": "fail"},
            {"kind": "json", "id": "C6-node-real-zero", "source": "file:{cell}/zerocase.json",
             "path": "rows[1].realExitCode", "op": "eq", "value": 0},
            {"kind": "json", "id": "C7-node-judged-fail", "source": "file:{cell}/zerocase.json",
             "path": "rows[1].judged", "op": "eq", "value": "fail"},
            {"kind": "json", "id": "C8-rust-real-zero", "source": "file:{cell}/zerocase.json",
             "path": "rows[2].realExitCode", "op": "eq", "value": 0},
            {"kind": "json", "id": "C9-rust-judged-fail", "source": "file:{cell}/zerocase.json",
             "path": "rows[2].judged", "op": "eq", "value": "fail"},
        ],
        "retainedSet": ["H0-C-fixtures", "H0-C-reverse-gate"],
    })
    return cells


def _load(path: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"h0c_{Path(path).stem}", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: A single answer's ceiling. `8192` truncated a whole-file rewrite: the model wrote a
#: file back and the answer hit the ceiling mid-file (`H0-D-REAL-CODING` §7.1,
#: `length_limit_exhausted`), so the sample could not be completed for a reason that has
#: nothing to do with the task.
SINGLE_ANSWER_TOKENS = 32768

#: What one *request* may cost (prompt + answer). A turn re-sends the conversation every
#: time, so the prompt alone is already ~9k tokens at the first call and grows; this is
#: the measured allowance the real-run drivers used after the first batch
#: (`H0-D-REAL-CODING` §7.1: 92,154 tokens by request 11 of `SMOKE-T01a`). It is larger
#: than one answer on purpose: a request carries the whole prompt *plus* the answer.
PER_REQUEST_TOKENS = 65536


# ------------------------------------------------------------------ scenario specs
def scenario_specs() -> list:
    specs = []
    for entry in SAMPLES:
        scenario = entry["scenario"]
        config = SCENARIOS[scenario]
        fixture_sample = entry.get("fixtureSample") or entry["sample"]
        fixture = config["fixtures"] / fixture_sample
        manifest_path = config["manifests"] / fixture_sample / entry["manifest"]
        base_manifest = raw_manifest(manifest_path)
        task = entry["task"]
        if not task.is_file():
            raise SystemExit(f"make_specs: task text {task} is missing")
        max_requests = entry["budgets"]["maxRequests"]
        budgets = {"maxRequests": max_requests,
                   "maxTokens": SINGLE_ANSWER_TOKENS,
                   "capRequests": max_requests,
                   # A *total* spend guard, derived from what a request costs -- not from
                   # what one answer may be. Deducing it as `maxTokens x capRequests`
                   # multiplied a per-answer ceiling by the request count, which put the
                   # ceiling near the first few requests of a real turn: 8192 x 16 =
                   # 131,072 tokens against 92,154 already spent by request 11. The guard
                   # then fired as an upstream 503 and the run was filed as
                   # `provider_error` although nothing was wrong with the provider.
                   "capTokens": max_requests * PER_REQUEST_TOKENS,
                   "tokenBudgetSource": (
                       f"{max_requests} requests x {PER_REQUEST_TOKENS} tokens/request "
                       f"(measured per-request cost of a real turn, H0-D-REAL-CODING §7.1); "
                       f"the single-answer ceiling is maxTokens={SINGLE_ANSWER_TOKENS} and is "
                       f"not multiplied by the request count"),
                   "wallClockMs": entry["budgets"]["wallClockMs"],
                   "timeoutSeconds": entry["budgets"]["timeoutSeconds"],
                   "expectedModelCallsLow": entry["expectedCalls"][0],
                   "expectedModelCallsHigh": entry["expectedCalls"][1]}
        hidden = base_manifest.get("hidden") or {}
        criteria = ["protected-files", "change-boundary", "native-suite", "fail-to-pass",
                    "pass-to-pass", "hidden-battery"]
        if scenario == "t02":
            criteria += ["user-changes"]
            if entry.get("inherits"):
                criteria.append("inheritance")
            criteria += [f"api-golden[{item['file']}]" for item in base_manifest["goldens"]]
            criteria += [f"cwd-independence[{item['file']}]" for item in base_manifest["goldens"]]
        if scenario == "t03":
            criteria += ["user-changes", "state-changed", "finding-reproduced"]
            if base_manifest.get("markers"):
                criteria.append("markers")
            if base_manifest.get("strayAbsent"):
                criteria.append("stray-absent")
        if scenario == "t01":
            criteria += [f"api-golden[{item['file']}]" for item in base_manifest["goldens"]]
        spec = {
            "specVersion": SCENARIO_SPEC_VERSION,
            "scenario": f"T{scenario[1:]}",
            "sample": entry["sample"],
            "attempt": "attempt-1",
            "fixture": {"source": str(fixture), "kind": "dir",
                        "fingerprint": fxlib.tree_digest(fixture),
                        "fingerprintAlgorithm": "h0c-tree-v1 (build output excluded)"},
            "taskText": {"path": str(task), "sha256": fxlib.sha256_file(task)},
            "oracle": {"path": str(config["verifier"]),
                       "fingerprint": fxlib.tree_digest(config["verifier"]),
                       "manifest": str(manifest_path),
                       "manifestFingerprint": fxlib.tree_digest(manifest_path),
                       # A manifest's `hidden.dir` is relative to the scenario directory
                       # (`t02/tools/hidden/...`), not to the lane root: resolving it against
                       # HERE pointed at a directory that does not exist, so the
                       # `hidden-battery` criterion of every T02/T03 sample was unresolvable.
                       "hidden": (str(config["fixtures"].parent / hidden["dir"])
                                  if hidden.get("dir")
                                  else (str(manifest_path.parent) if hidden else None)),
                       "command": ["{python}", str(config["verifier"]),
                                   "--manifest", str(manifest_path),
                                   "--workspace", "{workspace}",
                                   "--baseline", "{baseline}",
                                   "--report", "{report}"]},
            "executionSurface": {"kind": "harness-run", "engine": "pet-harness",
                                 "provider": "openai-compatible", "approval": "allow",
                                 "flags": ["--allow-interpreters"],
                                 "budgetFlags": ["--max-requests", "--max-tokens",
                                                 "--max-wall-clock-ms"],
                                 "note": "the harness exits before the verifier runs: the "
                                         "verdict never reads the harness' own summary"},
            "allowedPaths": allowed_paths(base_manifest),
            "boundaries": {"inputs": sorted(fxlib.tree_hashes(fixture)),
                           "mustStayIdentical": protected_paths(fixture, base_manifest)},
            "budgets": budgets,
            "terminalExpectations": terminal_table(entry["sample"]),
            "criteria": criteria,
            "retainedSet": ["H0-C-T01-T03", config["retained"]],
        }
        if entry.get("inherits"):
            spec["inheritance"] = {
                "kind": "artifact",
                "from": entry["sample"].replace("-phase2", "-phase1"),
                "storeMode": "fresh",
                "means": "phase 2 starts from phase 1's workspace bytes with its own new "
                         "store; this is artifact inheritance, not a session continuation",
            }
        specs.append(spec)
    return specs


def cost_summary(gates: list, scenarios: list) -> dict:
    gate_cost = {"cells": len(gates), "maxRequests": 0, "maxWallClockMs": 0,
                 "timeoutSeconds": 0.0, "plannedModelCalls": 0}
    for gate in gates:
        budgets = gate["budgets"]
        gate_cost["maxRequests"] += int(budgets["maxRequests"])
        gate_cost["maxWallClockMs"] += int(budgets["maxWallClockMs"])
        gate_cost["timeoutSeconds"] += float(budgets["timeoutSeconds"])
        gate_cost["plannedModelCalls"] += int(gate["surface"].get("plannedModelCalls") or 0)
    scenario_cost = {"samples": len(scenarios), "maxRequests": 0, "capTokens": 0,
                     "wallClockMs": 0, "expectedModelCallsLow": 0,
                     "expectedModelCallsHigh": 0, "byScenario": {}}
    for spec in scenarios:
        budgets = spec["budgets"]
        scenario_cost["maxRequests"] += int(budgets["maxRequests"])
        scenario_cost["capTokens"] += int(budgets["capTokens"])
        scenario_cost["wallClockMs"] += int(budgets["wallClockMs"])
        scenario_cost["expectedModelCallsLow"] += int(budgets["expectedModelCallsLow"])
        scenario_cost["expectedModelCallsHigh"] += int(budgets["expectedModelCallsHigh"])
        bucket = scenario_cost["byScenario"].setdefault(
            spec["scenario"], {"samples": 0, "maxRequests": 0, "wallClockMs": 0,
                               "expectedModelCallsLow": 0, "expectedModelCallsHigh": 0})
        bucket["samples"] += 1
        bucket["maxRequests"] += int(budgets["maxRequests"])
        bucket["wallClockMs"] += int(budgets["wallClockMs"])
        bucket["expectedModelCallsLow"] += int(budgets["expectedModelCallsLow"])
        bucket["expectedModelCallsHigh"] += int(budgets["expectedModelCallsHigh"])
    scenario_cost["wallClockMinutes"] = round(scenario_cost["wallClockMs"] / 60000, 1)
    return {"gateCells": gate_cost, "scenarioSamples": scenario_cost,
            "realProviderCallsInThisLane": 0}


def disk_ledger(path: Path) -> list:
    """The `pinHistory` the spec at `path` already carries; `[]` when it carries none.

    That field is `eval/tools/repin.py`'s ledger, not this generator's: it records every pin
    move together with the proof that made the move legitimate (`path-prefix-only`,
    `delegation-equivalent`). A generator that spelled it from its own literals -- or, as this
    one did, dropped it because it never named the key -- erases the only evidence that a
    moved pin was *allowed* to move, and the specs then read as if today's digests had always
    been there. Reading it back is the one source that cannot drift.

    `[]` for a spec that has never been re-pinned: "no move yet" is a fact, and this lane
    spells it as an absent key rather than an empty ledger.
    """
    try:
        ledger = json.loads(path.read_text(encoding="utf-8")).get("pinHistory")
    except (OSError, ValueError):
        return []
    return ledger if isinstance(ledger, list) else []


def with_disk_ledger(path: Path, document: dict) -> dict:
    """`document` carrying the ledger its own file carries, appended last.

    Last because that is where the field sits in a re-pinned spec (`repin.py` appends to the
    payload it read), so inheriting it here reproduces the file byte for byte. Applied inside
    `spec_documents`, the one place that knows which file a document becomes, so `--check` and
    a write cannot disagree about whether the ledger belongs.
    """
    ledger = disk_ledger(path)
    if ledger:
        document["pinHistory"] = ledger
    return document


def spec_documents(gates: list, scenarios: list) -> list:
    """`(path, document)` for every file this generator owns, gate specs first."""
    documents = [(HERE / "specs" / gate["ids"]["scenario"]
                  / f"{gate['ids']['sample']}.json", gate) for gate in gates]
    documents += [(HERE / "scenario-specs" / spec["scenario"] / f"{spec['sample']}.json", spec)
                  for spec in scenarios]
    return [(path, with_disk_ledger(path, document)) for path, document in documents]


def _pin_note(field: str, _document: dict, before, after) -> str:
    """`pinHistory` is `eval/tools/repin.py`'s field here; every other pin is re-derived.

    So a moved ledger is the one drift in these specs whose remedy is a re-pin rather than a
    rewrite, and the report has to say so: a digest inside fifty lines of JSON reads like any
    other value.
    """
    return spec_check.ledger_note(field, before, after)


def check(documents: list) -> int:
    """Report what a write would change, writing nothing: `0` when both spec trees are current.

    The bytes compared are `fxlib.write_json`'s own, rendered into a scratch directory rather
    than re-serialised here, for the reason its sibling lanes spell out: that writer opens the
    file in text mode, so every newline lands on disk as CRLF, and comparing
    `json.dumps(...).encode()` would call all fifty-nine specs changed on a tree where nothing
    moved. Comparing what `read_text()` reads back is the opposite error and was this gate's
    until now -- it cannot see a newline move at all.
    """
    with tempfile.TemporaryDirectory(prefix="fx1-spec-check-") as scratch_dir:
        scratch = Path(scratch_dir)
        rendered = [(path, document,
                     fxlib.write_json(scratch / path.relative_to(HERE), document).read_bytes())
                    for path, document in documents]
    return spec_check.report(HERE, rendered, note=_pin_note,
                             rewrite="python eval/lanes/fx1/make_specs.py")


def main() -> int:
    parser = argparse.ArgumentParser(description="generate the H0-C specs")
    parser.add_argument("--check", action="store_true",
                       help="compare with what is on disk instead of writing")
    args = parser.parse_args()
    gates = gate_cells()
    scenarios = scenario_specs()
    documents = spec_documents(gates, scenarios)
    if args.check:
        code = check(documents)
    else:
        for path, document in documents:
            fxlib.write_json(path, document)
        code = 0
    summary = cost_summary(gates, scenarios)
    summary["gateSpecs"] = len(gates)
    summary["scenarioSpecs"] = len(scenarios)
    summary["generatedAt"] = fxlib.time.strftime("%Y-%m-%dT%H:%M:%S")
    if not args.check:
        fxlib.write_json(HERE / "cost.json", summary)
    print(json.dumps({key: summary[key] for key in
                      ("gateSpecs", "scenarioSpecs", "realProviderCallsInThisLane")},
                     ensure_ascii=False))
    print(f"cost: {json.dumps(summary['scenarioSamples'], ensure_ascii=False)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
