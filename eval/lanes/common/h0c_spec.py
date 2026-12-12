"""Scenario spec for the H0-C doc/data samples (T04/T05/T06).

Same field names as the driver spec the H0-B lane settled on (`scenario`, `sample`,
`attempt`, `fixture`, `taskText`, `oracle`, `executionSurface`, `allowedPaths`,
`boundaries`, `budgets`, `terminalExpectations`, `criteria`, `retainedSet`), so the batch
that runs these with a real provider can consume them without a second format. Three
keys are H0-C specific and are documented here rather than in that report:

    artifacts      the paths the external verifier judges, and where they come from
    counterexamples  the red cases this sample owes (a verifier that cannot fail is not one)
    dryRun         what `--dry-run` must be able to prove without a provider

`pins()` re-reads the fixture, the task text and the verifier source from disk, so a spec
that drifted from the tree it names is `stale` -- a failure, not a rerun.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SPEC_VERSION = "h0c-scenario-1"

REQUIRED = (
    "specVersion",
    "scenario",
    "sample",
    "attempt",
    "fixture",
    "taskText",
    "oracle",
    "executionSurface",
    "allowedPaths",
    "boundaries",
    "budgets",
    "terminalExpectations",
    "criteria",
    "retainedSet",
)

H0C_EXTRA = ("artifacts", "counterexamples", "dryRun")

def _eval_core():
    """The single judge, found by walking up to the directory that owns `core.py`."""
    import importlib
    import sys

    for base in Path(__file__).resolve().parents:
        if (base / "core.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module("eval.core")
    raise ImportError(f"cannot find eval/core.py above {__file__}")

class SpecError(ValueError):
    """The spec cannot be executed as written (not a verdict about the model)."""


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def tree_fingerprint(root) -> str:
    """Delegates to `eval.core`: one algorithm, versioned.

    `h0b-tree-0` is the version this lane's pins were written in. A frozen version
    is kept readable on purpose; see `eval/legacy.py` for what each one got wrong.
    """
    return _eval_core().tree_digest(root, version="h0b-tree-0")

def fingerprint_of(source) -> str:
    """A tree or a file, hashed by the single judge."""
    return _eval_core().fingerprint_of(source, version="h0b-tree-0")

class ScenarioSpec:
    def __init__(self, path, raw: dict) -> None:
        self.path = Path(path)
        self.raw = raw
        missing = [key for key in REQUIRED if key not in raw]
        if missing:
            raise SpecError(f"{self.path.name}: missing keys {missing}")
        missing_h0c = [key for key in H0C_EXTRA if key not in raw]
        if missing_h0c:
            raise SpecError(f"{self.path.name}: missing H0-C keys {missing_h0c}")
        if raw["specVersion"] != SPEC_VERSION:
            raise SpecError(
                f"{self.path.name}: specVersion {raw['specVersion']!r} != {SPEC_VERSION!r}"
            )
        for key in ("scenario", "sample", "attempt"):
            if not str(raw[key]).strip():
                raise SpecError(f"{self.path.name}: {key} is empty")
        if not raw["criteria"]:
            raise SpecError(f"{self.path.name}: criteria is empty, so nothing is judged")

    # -- identity ---------------------------------------------------------------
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

    # -- the four things the driver used to decide in code ----------------------
    def task_text(self) -> str:
        return Path(self.raw["taskText"]["path"]).read_text(encoding="utf-8")

    def fixture(self) -> Path:
        return Path(self.raw["fixture"]["source"])

    def verifier(self) -> Path:
        return Path(self.raw["oracle"]["path"])

    def verification_command(self, *, workspace, report=None, extra=()) -> list:
        substitutions = {
            "workspace": str(workspace),
            "report": str(report or ""),
            "python": self.raw["oracle"].get("python") or "",
            "sample": self.sample,
        }
        command = []
        for part in self.raw["oracle"]["command"]:
            text = str(part)
            for key, value in substitutions.items():
                text = text.replace("{" + key + "}", value)
            if not text:
                continue
            command.append(text)
        command += [str(item) for item in extra]
        return command

    def verification_spec(self, *, workspace, report=None, extra=()) -> dict:
        return {
            "command": self.verification_command(workspace=workspace, report=report, extra=extra),
            "cwd": str(workspace),
            "expectExitCode": int(self.raw["oracle"].get("expectExitCode", 0)),
        }

    def cost(self) -> dict:
        budgets = self.raw["budgets"]
        return {
            "plannedModelCalls": int(budgets.get("maxRequests", 0)),
            "maxRequests": int(budgets.get("maxRequests", 0)),
            "capRequests": int(budgets.get("capRequests", 0)),
            "maxTokens": int(budgets.get("maxTokens", 0)),
            "capTokens": int(budgets.get("capTokens", 0)),
            "wallClockMs": int(budgets.get("wallClockMs", 0)),
            "timeoutSeconds": float(budgets.get("timeoutSeconds", 0)),
        }

    # -- acceptance ---------------------------------------------------------------
    def expectation(self, name: str = "normal") -> dict:
        table = self.raw["terminalExpectations"]
        if name not in table:
            raise SpecError(
                f"{self.path.name}: no terminalExpectations[{name!r}]; have {sorted(table)}")
        return table[name]

    def judge(self, name: str, observed: dict) -> tuple:
        """Apply the spec's expectation to what a run observed.

        Every entry is `{fact, op, value}`; an op this module does not know is a failure,
        never a pass -- a spec that cannot be evaluated is not evidence.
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

    # -- pins -------------------------------------------------------------------
    def pins(self) -> list:
        """The three things a spec promises, re-read from disk.

        A pin is a promise about specific bytes. Two ways of keeping that promise are not
        promises at all, and both used to pass because the comparison was `actual ==
        pinned`: a missing file whose pin is the string `absent`, and a pin that was
        written as `absent` in the first place. Both are failures now -- a spec that
        cannot name the bytes of its task text is a spec that was never finished.
        """
        rows = []
        fixture = self.fixture()
        rows.append(self._pin_row("fixture", fixture, self.raw["fixture"].get("fingerprint"),
                                  fingerprint_of(fixture)))
        task = Path(self.raw["taskText"]["path"])
        rows.append(self._pin_row(
            "taskText", task, self.raw["taskText"].get("sha256"),
            sha256_file(task) if task.is_file() else "absent", must_exist=True))
        oracle = self.raw["oracle"]
        rows.append(self._pin_row("oracle", Path(oracle["path"]), oracle.get("fingerprint"),
                                  fingerprint_of(oracle["path"])))
        return rows

    @staticmethod
    def _pin_row(what: str, source: Path, pinned, actual: str, *, must_exist: bool = False) -> dict:
        row = {"what": what, "source": str(source), "pinned": pinned, "actual": actual,
               "ok": False, "why": ""}
        exists = source.is_file() or source.is_dir()
        if (must_exist and not source.is_file()) or (not must_exist and not exists):
            row["why"] = "the pinned path does not exist"
            return row
        if not isinstance(pinned, str) or not pinned.startswith("sha256:"):
            row["why"] = f"pin {pinned!r} is not a sha256 fingerprint"
            return row
        if actual != pinned:
            row["why"] = "fingerprint does not match the pins"
            return row
        row["ok"] = True
        return row

    def stale_pins(self) -> list:
        return [row for row in self.pins() if not row["ok"]]

    def fingerprints(self) -> dict:
        return {
            "fixture": fingerprint_of(self.fixture()),
            "taskText": sha256_file(Path(self.raw["taskText"]["path"])),
            "oracle": fingerprint_of(self.raw["oracle"]["path"]),
        }


def load(path) -> ScenarioSpec:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SpecError(f"{path}: unreadable spec ({error})") from error
    return ScenarioSpec(path, raw)


def aggregate_cost(specs) -> dict:
    totals = {
        "samples": len(specs),
        "plannedModelCalls": 0,
        "maxRequests": 0,
        "capRequests": 0,
        "capTokens": 0,
        "wallClockMs": 0,
        "timeoutSeconds": 0.0,
        "byRetainedSet": {},
        "byScenario": {},
    }
    for spec in specs:
        cost = spec.cost()
        for key in ("plannedModelCalls", "maxRequests", "capRequests", "capTokens", "wallClockMs"):
            totals[key] += cost[key]
        totals["timeoutSeconds"] += cost["timeoutSeconds"]
        for name in spec.raw["retainedSet"]:
            bucket = totals["byRetainedSet"].setdefault(
                name, {"samples": 0, "maxRequests": 0, "capRequests": 0}
            )
            bucket["samples"] += 1
            bucket["maxRequests"] += cost["maxRequests"]
            bucket["capRequests"] += cost["capRequests"]
        bucket = totals["byScenario"].setdefault(
            spec.scenario, {"samples": 0, "maxRequests": 0, "capRequests": 0}
        )
        bucket["samples"] += 1
        bucket["maxRequests"] += cost["maxRequests"]
        bucket["capRequests"] += cost["capRequests"]
    return totals
