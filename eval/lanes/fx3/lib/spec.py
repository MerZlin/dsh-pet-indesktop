"""The H0-C spec: one JSON file describes one sample, and the pins make it checkable.

Same shape as H0-B's scenario spec, with three things this lane needs on top:

* `capability` — T07's samples are split by what the model declared about image input, so
  the sample *is* the declaration; the runner refuses to run a sample against a different
  one.
* `oracle.command` — the verifier is an argv template with `{workspace}`, `{wire}`,
  `{store}`, `{fixture}`, `{capability}`, `{report}` substitutions, so the spec, not the
  runner, decides what grades the run.
* `pins` cover four sources: the fixture job tree, the task text, the verifier source and
  the harness binary. Any of them moving is `stale` — a run graded against a moved oracle
  is not evidence, so it is refused rather than re-pinned silently.

`cost()` is a property of the spec, so a plan total is a sum and never a retyped number.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import util  # noqa: E402

SPEC_VERSION = "h0c-scenario-1"

REQUIRED = ("specVersion", "scenario", "sample", "attempt", "fixture", "taskText", "oracle",
            "executionSurface", "allowedPaths", "boundaries", "budgets",
            "terminalExpectations", "criteria", "retainedSet")


class SpecError(ValueError):
    """The spec cannot be run as written (not a verdict about a model)."""


class Spec:
    def __init__(self, path: Path, raw: dict) -> None:
        # Absolute, always: `path` reaches the verifier as `--spec`, and a verifier that
        # resolves it against its own cwd would read somebody else's file (or none) whenever
        # it is started from the repo root instead of this lane's directory.
        self.path = Path(path).resolve()
        self.raw = raw
        missing = [key for key in REQUIRED if key not in raw]
        if missing:
            raise SpecError(f"{self.path.name}: missing keys {missing}")
        if raw["specVersion"] != SPEC_VERSION:
            raise SpecError(f"{self.path.name}: specVersion {raw['specVersion']!r} != "
                            f"{SPEC_VERSION!r}")
        for key in ("scenario", "sample", "attempt"):
            if not str(raw[key]).strip():
                raise SpecError(f"{self.path.name}: {key} is empty")
        if raw.get("blocked"):
            reason = raw["blocked"].get("reason") if isinstance(raw["blocked"], dict) else ""
            if not reason:
                raise SpecError(f"{self.path.name}: blocked without a reason")

    # -- identity -------------------------------------------------------------------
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
    def capability(self) -> str:
        return str(self.raw.get("capability") or "supported")

    @property
    def label(self) -> str:
        return self.raw.get("label") or f"{self.scenario}-{self.sample}"

    @property
    def blocked(self) -> str | None:
        block = self.raw.get("blocked")
        if not block:
            return None
        return block.get("reason") if isinstance(block, dict) else str(block)

    # -- the tree the workspace starts from -----------------------------------------
    def fixture_job(self) -> Path:
        return Path(self.raw["fixture"]["source"])

    def fixture_workspace(self) -> Path:
        return self.fixture_job() / self.raw["fixture"].get("workspaceSubdir", "workspace")

    def task_text(self) -> str:
        return Path(self.raw["taskText"]["path"]).read_text(encoding="utf-8")

    def binary(self) -> Path:
        """The build this sample runs: what the spec declares, resolved by the entry.

        `PET_HARNESS_BIN` moves the canonical slot for every other reader of the tree, so a
        runner that spawned the declared path verbatim would grade a build that `validate`
        and `repin` never looked at. A declaration that names some *other* binary is
        honoured as written -- a spec that pins a copy is talking about that copy.
        """
        return util.binary_path(self.raw["executionSurface"].get("binary"))

    # -- the verifier ----------------------------------------------------------------
    def verifier_command(self, *, workspace: Path, wire: Path, store: Path,
                         report: Path) -> list:
        substitutions = {
            "workspace": str(workspace), "wire": str(wire), "store": str(store),
            "fixture": str(self.fixture_job()), "capability": self.capability,
            "report": str(report), "python": util.python_exe(),
            "spec": str(self.path),
        }
        command = []
        for part in self.raw["oracle"]["command"]:
            text = str(part)
            for key, value in substitutions.items():
                text = text.replace("{" + key + "}", value)
            if text:
                command.append(text)
        return command

    # -- budgets and cost -------------------------------------------------------------
    def budget(self, key: str, default=None):
        return self.raw["budgets"].get(key, default)

    def cost(self) -> dict:
        budgets = self.raw["budgets"]
        return {"plannedModelCalls": int(budgets.get("maxRequests", 0)),
                "maxRequests": int(budgets.get("maxRequests", 0)),
                "maxTokens": int(budgets.get("maxTokens", 0)),
                "capRequests": int(budgets.get("capRequests", 0)),
                "capTokens": int(budgets.get("capTokens", 0)),
                "wallClockMs": int(budgets.get("wallClockMs", 0)),
                "timeoutSeconds": float(budgets.get("timeoutSeconds", 0)),
                "estimatedCallsLow": int(budgets.get("estimatedCallsLow", 0)),
                "estimatedCallsHigh": int(budgets.get("estimatedCallsHigh", 0))}

    # -- expectations ------------------------------------------------------------------
    def expectation(self, name: str = "normal") -> dict:
        table = self.raw["terminalExpectations"]
        if name not in table:
            raise SpecError(f"{self.path.name}: no terminalExpectations[{name!r}]; "
                            f"have {sorted(table)}")
        return table[name]

    def judge(self, name: str, observed: dict) -> tuple:
        checks = []
        for entry in self.expectation(name).get("must", []):
            fact, want, op = entry["fact"], entry.get("value"), entry.get("op", "eq")
            actual = observed.get(fact)
            if op == "eq":
                ok = actual == want
            elif op == "ne":
                ok = actual != want
            elif op == "in":
                ok = actual in (want or [])
            elif op == "truthy":
                ok = bool(actual)
            elif op == "falsy":
                ok = not actual
            elif op == "intAtLeast":
                ok = actual is not None and int(actual) >= int(want)
            elif op == "intAtMost":
                ok = actual is not None and int(actual) <= int(want)
            else:
                ok, actual = False, f"<unknown op {op}>"
            checks.append({"fact": fact, "op": op, "expected": want, "actual": actual,
                           "status": "pass" if ok else "fail"})
        return (not [item for item in checks if item["status"] != "pass"], checks)

    # -- pins ---------------------------------------------------------------------------
    def pins(self) -> list:
        rows = []
        job = self.fixture_job()
        rows.append({"what": "fixture", "source": str(job),
                     "pinned": self.raw["fixture"].get("fingerprint"),
                     "actual": util.tree_fingerprint(job),
                     "ok": util.tree_fingerprint(job) == self.raw["fixture"].get("fingerprint")})
        task = Path(self.raw["taskText"]["path"])
        digest = util.sha256_file(task) if task.is_file() else "absent"
        rows.append({"what": "taskText", "source": str(task),
                     "pinned": self.raw["taskText"].get("sha256"), "actual": digest,
                     "ok": digest == self.raw["taskText"].get("sha256")})
        oracle = self.raw["oracle"]
        for name in oracle.get("paths") or [oracle.get("path")]:
            if not name:
                continue
            path = Path(name)
            actual = util.sha256_file(path) if path.is_file() else "absent"
            pinned = (oracle.get("fingerprints") or {}).get(str(path)) or oracle.get("fingerprint")
            rows.append({"what": f"oracle:{path.name}", "source": str(path),
                         "pinned": pinned, "actual": actual, "ok": actual == pinned})
        binary = self.binary()
        record = util.identity(binary)
        declared = self.raw["executionSurface"].get("binaryFingerprint")
        rows.append({"what": "harnessBinary", "source": str(binary),
                     "pinned": declared, "actual": record["harnessSha256"],
                     "ok": util.matches(declared, record["harnessSha256"])})
        return rows

    def stale_pins(self) -> list:
        return [row for row in self.pins() if not row["ok"]]


def load(path: Path) -> Spec:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SpecError(f"{path}: unreadable spec ({error})") from error
    return Spec(path, raw)


def aggregate(specs) -> dict:
    totals = {"samples": len(specs), "blocked": 0, "plannedModelCalls": 0,
              "capRequests": 0, "capTokens": 0, "wallClockMs": 0,
              "estimatedCallsLow": 0, "estimatedCallsHigh": 0,
              "byScenario": {}, "byRetainedSet": {}}
    for spec in specs:
        cost = spec.cost()
        if spec.blocked:
            totals["blocked"] += 1
        for key in ("plannedModelCalls", "capRequests", "capTokens", "wallClockMs",
                    "estimatedCallsLow", "estimatedCallsHigh"):
            totals[key] += cost[key]
        scenario = totals["byScenario"].setdefault(
            spec.scenario, {"samples": 0, "plannedModelCalls": 0, "capRequests": 0,
                            "estimatedCallsLow": 0, "estimatedCallsHigh": 0, "blocked": 0})
        scenario["samples"] += 1
        scenario["blocked"] += 1 if spec.blocked else 0
        for key in ("plannedModelCalls", "capRequests", "estimatedCallsLow",
                    "estimatedCallsHigh"):
            scenario[key] += cost[key]
        for name in spec.raw["retainedSet"]:
            bucket = totals["byRetainedSet"].setdefault(
                name, {"samples": 0, "capRequests": 0, "estimatedCallsHigh": 0})
            bucket["samples"] += 1
            bucket["capRequests"] += cost["capRequests"]
            bucket["estimatedCallsHigh"] += cost["estimatedCallsHigh"]
    return totals
