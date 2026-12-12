"""The scenario spec the real-provider runners read instead of hard-coding a sample.

`d1-coding/tools/run_scenario.py` used to decide four things inside its own body: which
file held the task text (`task/stage{stage}.md`), which tree the workspace was copied
from, which command verified it, and what the budgets were. That is one sample written
in code, so every new sample meant either a new runner or an edit that silently changed
what the old samples meant.

A scenario spec states those four things, plus the pins that make them checkable:

    scenario / sample / attempt    which run this is
    fixture                        the tree the workspace starts from (+ fingerprint)
    taskText                       the file the submission text comes from (+ digest)
    oracle                         the verifier command (+ fingerprint of its source)
    executionSurface               engine, binary, approval, flags
    allowedPaths / boundaries      what may change and what may not
    budgets                        requests, tokens, wall clock, process timeout
    terminalExpectations           what each ending means, per expected outcome
    criteria                       the machine-checkable acceptance entries
    retainedSet                    which set a total counts this run in

`cost()` is computed from the spec, so a report never adds up numbers by hand: the sum
of what the selected samples are allowed to spend is a property of the specs.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import h0b_core as core  # noqa: E402

SPEC_VERSION = "h0b-scenario-1"

REQUIRED = (
    "specVersion", "scenario", "sample", "attempt", "fixture", "taskText", "oracle",
    "executionSurface", "allowedPaths", "boundaries", "budgets",
    "terminalExpectations", "criteria", "retainedSet",
)


class ScenarioSpecError(ValueError):
    """The spec cannot be run as written (not a verdict about a model)."""


class ScenarioSpec:
    def __init__(self, path: Path, raw: dict) -> None:
        self.path = Path(path)
        self.raw = raw
        missing = [key for key in REQUIRED if key not in raw]
        if missing:
            raise ScenarioSpecError(f"{self.path.name}: missing keys {missing}")
        if raw["specVersion"] != SPEC_VERSION:
            raise ScenarioSpecError(
                f"{self.path.name}: specVersion {raw['specVersion']!r} != {SPEC_VERSION!r}")
        for key in ("scenario", "sample", "attempt"):
            if not str(raw[key]).strip():
                raise ScenarioSpecError(f"{self.path.name}: {key} is empty")

    # -- identity -- ------------------------------------------------------------
    @property
    def scenario(self) -> str:
        return str(self.raw["scenario"])

    @property
    def sample(self) -> str:
        return str(self.raw["sample"])

    @property
    def attempt(self) -> str:
        return str(self.raw["attempt"])

    @property
    def label(self) -> str:
        return self.raw.get("label") or f"{self.scenario}-{self.sample}"

    # -- the four things the old driver decided in code -- -----------------------
    def task_text(self) -> str:
        path = Path(self.raw["taskText"]["path"])
        return path.read_text(encoding="utf-8")

    def fixture(self) -> Path:
        return Path(self.raw["fixture"]["source"])

    def verification_command(self, *, workspace: Path, report: Path,
                             baseline: Path | None = None) -> list:
        substitutions = {
            "workspace": str(workspace),
            "report": str(report),
            "baseline": str(baseline) if baseline else "",
            "spec": str(self.raw["oracle"].get("spec") or ""),
            "python": self.raw["oracle"].get("python") or core.python_exe(),
        }
        command = []
        for part in self.raw["oracle"]["command"]:
            text = str(part)
            for key, value in substitutions.items():
                text = text.replace("{" + key + "}", value)
            if not text:
                continue
            command.append(text)
        return command

    def verification_spec(self, *, workspace: Path, report: Path,
                          baseline: Path | None = None, extra=()) -> dict:
        command = self.verification_command(workspace=workspace, report=report,
                                            baseline=baseline)
        command += [str(item) for item in extra]
        return {"command": command, "cwd": str(workspace),
                "expectExitCode": int(self.raw["oracle"].get("expectExitCode", 0))}

    # -- budgets -- --------------------------------------------------------------
    def budget(self, key: str, default=None):
        return self.raw["budgets"].get(key, default)

    def cost(self) -> dict:
        budgets = self.raw["budgets"]
        return {
            "plannedModelCalls": int(budgets.get("maxRequests", 0)),
            "maxRequests": int(budgets.get("maxRequests", 0)),
            "maxTokens": int(budgets.get("maxTokens", 0)),
            "capRequests": int(budgets.get("capRequests", 0)),
            "capTokens": int(budgets.get("capTokens", 0)),
            "wallClockMs": int(budgets.get("wallClockMs", 0)),
            "timeoutSeconds": float(budgets.get("timeoutSeconds", 0)),
        }

    # -- acceptance -- -----------------------------------------------------------
    def expectation(self, name: str = "normal") -> dict:
        table = self.raw["terminalExpectations"]
        if name not in table:
            raise ScenarioSpecError(
                f"{self.path.name}: no terminalExpectations[{name!r}]; have {sorted(table)}")
        return table[name]

    def judge(self, name: str, observed: dict) -> tuple:
        """Apply the spec's expectation to what the run observed.

        Every expectation is a list of `{fact, op, value}` entries; an op this module
        does not know is a failure, never a pass -- a spec that cannot be evaluated is
        not evidence.
        """
        expected = self.expectation(name)
        checks = []
        for entry in expected.get("must", []):
            fact = entry["fact"]
            actual = observed.get(fact)
            want = entry.get("value")
            op = entry.get("op", "eq")
            if op == "eq":
                ok = actual == want
            elif op == "ne":
                ok = actual != want
            elif op == "in":
                ok = actual in (want or [])
            elif op == "contains":
                ok = want in (actual or [])
            elif op == "truthy":
                ok = bool(actual)
            elif op == "falsy":
                ok = not actual
            elif op == "intAtLeast":
                ok = actual is not None and int(actual) >= int(want)
            elif op == "intAtMost":
                ok = actual is not None and int(actual) <= int(want)
            else:
                ok = False
                actual = f"<unknown op {op}>"
            checks.append({"fact": fact, "op": op, "expected": want, "actual": actual,
                           "status": "pass" if ok else "fail"})
        failed = [item for item in checks if item["status"] != "pass"]
        return (not failed), checks

    # -- pins --------------------------------------------------------------------
    def pins(self) -> list:
        rows = []
        fixture = Path(self.raw["fixture"]["source"])
        actual = core.fingerprint_of(fixture, kind=self.raw["fixture"].get("kind", "dir"))
        rows.append({"what": "fixture", "source": str(fixture),
                     "pinned": self.raw["fixture"].get("fingerprint"), "actual": actual,
                     "ok": actual == self.raw["fixture"].get("fingerprint")})
        task = Path(self.raw["taskText"]["path"])
        digest = core.sha256_file(task) if task.is_file() else "absent"
        rows.append({"what": "taskText", "source": str(task),
                     "pinned": self.raw["taskText"].get("sha256"), "actual": digest,
                     "ok": digest == self.raw["taskText"].get("sha256")})
        oracle = self.raw["oracle"]
        if oracle.get("path"):
            path = Path(oracle["path"])
            actual_oracle = core.fingerprint_of(path, kind="file")
            rows.append({"what": "oracle", "source": str(path),
                         "pinned": oracle.get("fingerprint"), "actual": actual_oracle,
                         "ok": actual_oracle == oracle.get("fingerprint")})
        return rows

    def stale_pins(self) -> list:
        return [row for row in self.pins() if not row["ok"]]


def load(path: Path) -> ScenarioSpec:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ScenarioSpecError(f"{path}: unreadable spec ({error})") from error
    return ScenarioSpec(path, raw)


def aggregate_cost(specs) -> dict:
    """Totals over the selected specs -- quoted by the report, never retyped."""
    totals = {"samples": len(specs), "plannedModelCalls": 0, "maxRequests": 0,
              "capRequests": 0, "capTokens": 0, "wallClockMs": 0,
              "byRetainedSet": {}, "byScenario": {}}
    for spec in specs:
        cost = spec.cost()
        for key in ("plannedModelCalls", "maxRequests", "capRequests", "capTokens",
                    "wallClockMs"):
            totals[key] += cost[key]
        for name in spec.raw["retainedSet"]:
            bucket = totals["byRetainedSet"].setdefault(
                name, {"samples": 0, "maxRequests": 0, "capRequests": 0})
            bucket["samples"] += 1
            bucket["maxRequests"] += cost["maxRequests"]
            bucket["capRequests"] += cost["capRequests"]
        bucket = totals["byScenario"].setdefault(
            spec.scenario, {"samples": 0, "maxRequests": 0, "capRequests": 0})
        bucket["samples"] += 1
        bucket["maxRequests"] += cost["maxRequests"]
        bucket["capRequests"] += cost["capRequests"]
    return totals
