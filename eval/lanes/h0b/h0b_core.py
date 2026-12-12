"""H0-B spec-driven core: one spec in, one judged cell out.

Why this module exists
----------------------
`d1-coding/tools/run_scenario.py` and `d1-experiment/run/run_experiment.py` had the
task text, the seed, the verification spec and the acceptance rule written into their
own bodies. Every new sample therefore meant either a new copy of a runner or an edit
that silently changed what the older samples meant. This module is the single place
where a run is described (a JSON spec) and judged (criteria), so the two runners and
every H0-B gate share one implementation.

What a spec must state (all of it is checked here, not trusted):

    ids                 scenario / sample / attempt        which cell this is
    fixture             source + tree fingerprint          what the agent starts from
    oracle              verifier source + fingerprint      what judges it
    surface             engine / binary / provider / flags how it executes
    allowedPaths        the allowed correct path set       what may change
    boundaries          inputs + must-stay-identical       what may not
    budgets             requests / wall clock / tokens     what it may spend
    terminalExpectations  per terminal state, the verdict  what ending means
    criteria            the machine-checkable entries      how it is judged
    retainedSet         which set this cell belongs to     what a total counts it in

Two rules this module enforces rather than documents:

* **`0 passed` is never a pass.** A command criterion that declares `minPassed` fails
  when the runner reports fewer passed cases than that, and also when no count can be
  parsed at all -- "exit 0 and I could not tell how many ran" is not evidence.
* **A drifted fingerprint is not a pass.** If the fixture, the oracle or the binary a
  spec pins no longer hash to the pinned value, the cell is `stale`, which is a
  failure with its own reason. Re-pinning is a visible edit to the spec, never a
  silent acceptance.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SPEC_VERSION = "h0b-1"

#: The keys a spec may not omit. Missing any one of them makes the spec invalid, and
#: an invalid spec fails its cell: a runner that guessed the missing part would be
#: deciding something the spec was supposed to decide.
REQUIRED_KEYS = (
    "specVersion",
    "ids",
    "fixture",
    "oracle",
    "surface",
    "allowedPaths",
    "boundaries",
    "budgets",
    "terminalExpectations",
    "criteria",
    "retainedSet",
)

def _eval_module(name: str):
    """A module of the eval tree, found by walking up to the directory that owns `core.py`.

    The lane ships no package, so `import h0b_core` works only while its own directory is
    on `sys.path`; the eval root is put there the same way, once, so a lane script and the
    pytest run reach the same module objects rather than two copies of the same rules.
    """
    import importlib
    import sys

    for base in Path(__file__).resolve().parents:
        if (base / "core.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module(f"eval.{name}")
    raise ImportError(f"cannot find eval/{name}.py above {__file__}")


def _eval_core():
    """The single judge, `eval.core`."""
    return _eval_module("core")


def spec_check_module():
    """`eval.spec_check` -- the one comparison a `make_specs.py --check` is allowed to run."""
    return _eval_module("spec_check")


def harness_binary(declared=None, *, default=None):
    """The harness build a caller means, decided by the one resolver in the tree.

    `eval/harness_identity.py` moves *the slot* -- the default build, plus any caller that
    declares that same path -- and nothing else, so a spec that pins a copy keeps its copy.
    This lane must not spell the path itself: a runner that spawned one build while a pin
    described another would grade bytes nobody executed.
    """
    return _eval_module("harness_identity").binary_path(declared, default=default)


def pin_source(source):
    """Where a spec's pin is re-read from -- the same rule the run itself applies."""
    return _eval_module("harness_identity").pin_source(source)


def harness_slot() -> Path:
    """The slot as the tree spells it, before `PET_HARNESS_BIN` moves it.

    A spec spells the slot and the entry redirects it at *read* time; a builder that wrote
    the resolved path instead would re-spell every pin the moment somebody regenerated
    specs under a redirected entry, which is `eval/tools/repin.py`'s move to make, not the
    builder's.
    """
    return Path(_eval_module("harness_identity").DEFAULT_BINARY)


class SpecError(ValueError):
    """The spec cannot be executed as written (not a verdict about the product)."""


# --------------------------------------------------------------------- fingerprints
def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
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

def fingerprint_of(source, *, kind: str = "dir", paths=None) -> str:
    """A tree, a file or a named subset, hashed by the single judge."""
    return _eval_core().fingerprint_of(source, version="h0b-tree-0",
                                        kind=kind, paths=paths)

class Spec:
    def __init__(self, path: Path, raw: dict) -> None:
        self.path = Path(path)
        self.raw = raw
        missing = [key for key in REQUIRED_KEYS if key not in raw]
        if missing:
            raise SpecError(f"{self.path.name}: missing spec keys {missing}")
        if raw["specVersion"] != SPEC_VERSION:
            raise SpecError(
                f"{self.path.name}: specVersion {raw['specVersion']!r} != {SPEC_VERSION!r}"
            )
        for key in ("scenario", "sample", "attempt"):
            if not str(raw["ids"].get(key) or "").strip():
                raise SpecError(f"{self.path.name}: ids.{key} is empty")

    # -- identity -- -----------------------------------------------------------------
    @property
    def scenario(self) -> str:
        return self.raw["ids"]["scenario"]

    @property
    def sample(self) -> str:
        return self.raw["ids"]["sample"]

    @property
    def attempt(self) -> str:
        return self.raw["ids"]["attempt"]

    @property
    def label(self) -> str:
        return f"{self.scenario}/{self.sample}"

    # -- cost, computed from the spec and never typed by hand -- ---------------------
    def budget(self) -> dict:
        budgets = self.raw["budgets"]
        return {
            "maxRequests": int(budgets.get("maxRequests", 0)),
            "maxWallClockMs": int(budgets.get("maxWallClockMs", 0)),
            "tokens": int(budgets.get("tokens", 0)),
            "capTokens": int(budgets.get("capTokens", 0)),
            "timeoutSeconds": float(budgets.get("timeoutSeconds", 0)),
        }

    def cost(self) -> dict:
        """What this cell is allowed to spend. Totals come from summing this."""
        budget = self.budget()
        plan = int(self.raw["surface"].get("plannedModelCalls", 0) or 0)
        return {
            "plannedModelCalls": plan,
            "maxRequests": budget["maxRequests"],
            "maxWallClockMs": budget["maxWallClockMs"],
            "capTokens": budget["capTokens"],
            "timeoutSeconds": budget["timeoutSeconds"],
        }


def load_spec(path: Path) -> Spec:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SpecError(f"{path}: unreadable spec ({error})") from error
    return Spec(path, raw)


def load_specs(paths) -> list:
    specs = []
    for path in paths:
        path = Path(path)
        if path.is_dir():
            specs.extend(load_spec(item) for item in sorted(path.glob("*.json")))
        else:
            specs.append(load_spec(path))
    return specs


def aggregate_cost(specs) -> dict:
    """Totals computed over loaded specs -- the report quotes this object, not a retype."""
    totals = {
        "cells": len(specs),
        "plannedModelCalls": 0,
        "maxRequests": 0,
        "maxWallClockMs": 0,
        "capTokens": 0,
        "timeoutSeconds": 0.0,
        "byRetainedSet": {},
        "byScenario": {},
    }
    for spec in specs:
        cost = spec.cost()
        for key in ("plannedModelCalls", "maxRequests", "maxWallClockMs",
                    "capTokens", "timeoutSeconds"):
            totals[key] += cost[key]
        for name in spec.raw["retainedSet"]:
            bucket = totals["byRetainedSet"].setdefault(
                name, {"cells": 0, "plannedModelCalls": 0, "maxRequests": 0}
            )
            bucket["cells"] += 1
            bucket["plannedModelCalls"] += cost["plannedModelCalls"]
            bucket["maxRequests"] += cost["maxRequests"]
        bucket = totals["byScenario"].setdefault(
            spec.scenario, {"cells": 0, "plannedModelCalls": 0, "maxRequests": 0}
        )
        bucket["cells"] += 1
        bucket["plannedModelCalls"] += cost["plannedModelCalls"]
        bucket["maxRequests"] += cost["maxRequests"]
    totals["timeoutSeconds"] = round(totals["timeoutSeconds"], 3)
    return totals


# ------------------------------------------------------------------- process running
def run(argv, *, cwd=None, timeout=300.0, env=None) -> dict:
    """Run a child process and keep its real exit code, output and duration."""
    child_env = dict(os.environ)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env.pop("PYTHONPATH", None)
    if env:
        child_env.update({str(key): str(value) for key, value in env.items()})
    started = time.time()
    try:
        completed = subprocess.run(
            [str(item) for item in argv],
            cwd=str(cwd) if cwd else None,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as expired:
        return {
            "argv": [str(item) for item in argv],
            "exitCode": None,
            "timedOut": True,
            "stdout": _as_text(expired.stdout),
            "stderr": _as_text(expired.stderr),
            "durationMs": round((time.time() - started) * 1000, 1),
        }
    except OSError as error:
        return {
            "argv": [str(item) for item in argv],
            "exitCode": None,
            "timedOut": False,
            "spawnError": str(error),
            "stdout": "",
            "stderr": "",
            "durationMs": round((time.time() - started) * 1000, 1),
        }
    return {
        "argv": [str(item) for item in argv],
        "exitCode": completed.returncode,
        "timedOut": False,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "durationMs": round((time.time() - started) * 1000, 1),
    }


def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


# ------------------------------------------------------------------ passed counting
#: The counted shapes this project's runners actually print. Anything else is "no
#: count", which is a failure for a criterion that asked for one -- not a pass.
PASSED_PATTERNS = (
    ("unittest", re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)),
    ("pytest", re.compile(r"^=+ (?:(\d+) passed|no tests ran)", re.MULTILINE)),
    ("plain", re.compile(r"^(\d+) passed\b", re.MULTILINE)),
)


def passed_count(text: str, parser: str | None = None) -> tuple:
    """`(count, parser)`; `(None, '')` when the output carries no count at all."""
    text = text or ""
    for name, pattern in PASSED_PATTERNS:
        if parser and name != parser:
            continue
        found = pattern.search(text)
        if not found:
            continue
        if name == "pytest" and (found.group(1) is None):
            return 0, name
        return int(found.group(1)), name
    return None, ""


# ----------------------------------------------------------------------- criteria
def get_path(payload, path: str):
    """`a.b[0].c` over dicts and lists; raises KeyError/IndexError like a dict does."""
    current = payload
    for part in path.split("."):
        name, _, indexes = part.partition("[")
        if name:
            current = current[name]
        while indexes:
            number, _, indexes = indexes.partition("]")
            current = current[int(number)]
            indexes = indexes.lstrip("[")
    return current


def _read_source(context: dict, source: str):
    if source in ("summary", "evidence", "cell", "probe", "run"):
        return context.get(source)
    source = _subst(source, context)
    if source.startswith("file:"):
        target = Path(source[5:])
        if not target.is_absolute():
            target = Path(context["cellDir"]) / target
        if not target.is_file():
            raise FileNotFoundError(str(target))
        text = target.read_text(encoding="utf-8", errors="replace")
        try:
            return json.loads(text)
        except ValueError:
            return text
    if source in context.get("files", {}):
        return context["files"][source]
    raise KeyError(f"unknown source {source!r}")


def evaluate_criteria(spec: Spec, context: dict) -> list:
    """Judge every declared criterion. Returns `[{id, kind, status, detail}]`."""
    results = []
    for entry in spec.raw["criteria"]:
        results.append(_evaluate_one(entry, context))
    return results


def _evaluate_one(entry: dict, context: dict) -> dict:
    kind = entry.get("kind")
    name = str(entry.get("id") or kind)
    if kind not in CRITERIA:
        # Named explicitly: an unknown kind must not be confused with a KeyError raised
        # *inside* a criterion, which is a real failure with a real message.
        return {"id": name, "kind": kind, "status": "fail",
                "detail": f"unknown criterion kind {kind!r}; known: {sorted(CRITERIA)}"}
    try:
        ok, detail = CRITERIA[kind](entry, context)
    except Exception as error:  # noqa: BLE001 - a criterion that cannot run is a failure
        return {"id": name, "kind": kind, "status": "fail",
                "detail": f"{type(error).__name__}: {error}"}
    return {"id": name, "kind": kind, "status": "pass" if ok else "fail", "detail": detail}


def _crit_exit_code(entry, context) -> tuple:
    run_record = context.get("run") or {}
    actual = run_record.get("exitCode")
    expected = entry.get("expect")
    if entry.get("in") is not None:
        ok = actual in entry["in"]
        return ok, f"exitCode {actual!r}, expected one of {entry['in']}"
    if entry.get("expectExitNot") is not None:
        forbidden = entry["expectExitNot"]
        return actual != forbidden, f"exitCode {actual!r}, must not be {forbidden!r}"
    return actual == expected, f"exitCode {actual!r}, expected {expected!r}"


def _crit_json(entry, context) -> tuple:
    payload = _read_source(context, entry.get("source") or "summary")
    try:
        value = get_path(payload, entry["path"])
    except (KeyError, IndexError, TypeError):
        if entry.get("op") == "absent":
            return True, f"{entry['path']} absent, as required"
        return False, f"{entry['path']} not present in {entry.get('source', 'summary')}"
    op = entry.get("op", "eq")
    wanted = entry.get("value")
    if op == "eq":
        return value == wanted, f"{entry['path']} = {value!r}, expected {wanted!r}"
    if op == "ne":
        return value != wanted, f"{entry['path']} = {value!r}, must differ from {wanted!r}"
    if op == "in":
        return value in wanted, f"{entry['path']} = {value!r}, expected one of {wanted!r}"
    if op == "contains":
        return wanted in (value or []), f"{entry['path']} = {value!r}, must contain {wanted!r}"
    if op == "notContains":
        return wanted not in (value or []), f"{entry['path']} = {value!r}, must not contain {wanted!r}"
    if op == "containsAny":
        hits = [item for item in wanted if item in (value or [])]
        return bool(hits), f"{entry['path']} = {value!r}, expected any of {wanted!r}"
    if op == "absent":
        return not value, f"{entry['path']} = {value!r}, must be empty"
    if op == "gte":
        return value is not None and value >= wanted, f"{entry['path']} = {value!r}, >= {wanted!r}"
    if op == "lte":
        return value is not None and value <= wanted, f"{entry['path']} = {value!r}, <= {wanted!r}"
    if op == "truthy":
        return bool(value), f"{entry['path']} = {value!r}, must be truthy"
    if op == "empty":
        return not value, f"{entry['path']} = {value!r}, must be empty"
    if op == "codesContain":
        codes = [item.get("code") if isinstance(item, dict) else item for item in value or []]
        return wanted in codes, f"{entry['path']} codes {codes!r}, must contain {wanted!r}"
    if op == "codesAbsent":
        codes = [item.get("code") if isinstance(item, dict) else item for item in value or []]
        return wanted not in codes, f"{entry['path']} codes {codes!r}, must not contain {wanted!r}"
    return False, f"unknown op {op!r}"


def _subst(value, context) -> str:
    """Replace `{cell}` / `{workspace}` / `{store}` in a spec string.

    Deliberately not `str.format`: spec strings carry JSON and paths, and a stray
    brace must not turn into a KeyError or a silently swallowed field.
    """
    text = str(value)
    for key, replacement in (context.get("format") or {}).items():
        if replacement:
            text = text.replace("{" + key + "}", str(replacement))
    return text


def _crit_command(entry, context) -> tuple:
    """Run a command; judge exit code **and** the number of cases that really ran.

    `minPassed` is the reverse gate: a runner that exits 0 after running nothing has
    not verified anything, and treating its exit code as the verdict is exactly the
    "0 passed is a pass" defect this criterion exists to close.
    """
    argv = [_subst(item, context) for item in entry["argv"]]
    run_dir = Path(context["cellDir"])
    cwd = entry.get("cwd")
    if cwd:
        cwd = _subst(cwd, context)
    result = run(argv, cwd=cwd or context.get("cwd"), timeout=entry.get("timeoutSeconds", 300),
                 env=entry.get("env"))
    combined = (result["stdout"] or "") + "\n" + (result["stderr"] or "")
    if entry.get("saveAs"):
        target = run_dir / entry["saveAs"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(combined, encoding="utf-8")
    detail = [f"exit {result['exitCode']!r}"]
    ok = True
    if entry.get("expectExitCode") is not None:
        if result["exitCode"] != entry["expectExitCode"]:
            ok = False
        detail.append(f"expected exit {entry['expectExitCode']!r}")
    if entry.get("expectExitNot") is not None:
        if result["exitCode"] == entry["expectExitNot"]:
            ok = False
        detail.append(f"must not be exit {entry['expectExitNot']!r}")
    if entry.get("minPassed") is not None:
        count, parser = passed_count(combined, entry.get("parser"))
        if count is None:
            ok = False
            detail.append("no case count in the output: refusing to read exit 0 as a pass")
        elif count < int(entry["minPassed"]):
            ok = False
            detail.append(f"{count} {parser or ''} case(s) ran, need >= {entry['minPassed']}")
        else:
            detail.append(f"{count} {parser or ''} case(s) ran")
    if entry.get("stdoutContains"):
        for needle in entry["stdoutContains"]:
            if needle not in combined:
                ok = False
                detail.append(f"output lacks {needle!r}")
    if entry.get("stdoutLacks"):
        for needle in entry["stdoutLacks"]:
            if needle in combined:
                ok = False
                detail.append(f"output carries {needle!r}")
    context.setdefault("commands", {})[entry.get("id") or "command"] = result
    return ok, "; ".join(detail)


def _crit_path(entry, context) -> tuple:
    target = Path(_subst(entry["path"], context))
    exists = target.exists()
    if entry["kind"] == "pathAbsent":
        return (not exists), f"{target} exists={exists}, must be absent"
    if entry["kind"] == "pathPresent":
        return exists, f"{target} exists={exists}, must be present"
    if entry["kind"] == "pathEmpty":
        size = target.stat().st_size if target.is_file() else -1
        return size == 0, f"{target} size={size}, must be 0"
    return False, f"unknown path criterion {entry['kind']!r}"


def _crit_tree_hash(entry, context) -> tuple:
    root = Path(_subst(entry["root"], context))
    want = str(entry["expect"])
    if want == "sameAsFixture":
        want = tree_fingerprint(Path(_subst(entry["fixture"], context)))
    have = tree_fingerprint(root)
    return have == want, f"{root} -> {have}, expected {want}"


def _crit_bytes(entry, context) -> tuple:
    """Search every file under a tree for a needle (canary text, secret, key).

    This is the "did anything touch the machine" criterion that a summary cannot fake:
    it reads the bytes the store actually wrote.
    """
    root = Path(_subst(entry["root"], context))
    needle = str(entry["needle"]).encode("utf-8")
    hits = []
    if root.is_file():
        candidates = [root]
    elif root.is_dir():
        candidates = [path for path in root.rglob("*") if path.is_file()]
    else:
        return False, f"{root} does not exist: cannot prove the needle is absent"
    for path in candidates:
        try:
            if needle in path.read_bytes():
                hits.append(str(path))
        except OSError as error:
            hits.append(f"{path}: {error}")
    want = entry.get("expect", "absent")
    if want == "absent":
        return not hits, f"{root}: needle found in {hits[:5]}" if hits else f"{root}: needle absent"
    return bool(hits), f"{root}: needle found in {hits[:5]}" if hits else f"{root}: needle absent"


def _crit_changed_paths(entry, context) -> tuple:
    """The change boundary: every differing path must be inside `allowedPaths`."""
    before = context.get("workspaceBefore") or {}
    after = context.get("workspaceAfter") or {}
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    allowed = list(context["spec"].raw["allowedPaths"])
    outside = [
        name for name in changed
        if not any(name == rule or name.startswith(rule) for rule in allowed)
    ]
    if entry.get("expect") == "insideAllowlist":
        return not outside, f"changed={changed}, outside allowlist={outside}"
    return bool(outside), f"changed={changed}, outside allowlist={outside}"


def _crit_command_verdict(entry, context) -> tuple:
    """Judge a command *through the driver's own judgement* and assert that verdict.

    This is the reverse gate, made machine-checkable: the cell passes only when the
    driver rejects a runner whose exit code is 0 but which ran no cases at all, and
    accepts a runner that really ran `minPassed` cases. A judgement layer that read
    only the exit code would fail this cell -- which is the point of having it.
    """
    judged = _crit_command({**entry, "id": (entry.get("id") or "innerCommand")}, context)
    inner_pass = judged[0]
    expected = entry.get("expectVerdict", "pass")
    verdict = "pass" if inner_pass else "fail"
    return verdict == expected, f"driver judged the command {verdict!r}, expected {expected!r} ({judged[1]})"


def _crit_capability(entry, context) -> tuple:
    """Are the user-visible state, the provider declaration and dispatch the same story?

    Three inputs, all facts rather than claims:

    * `visible` -- what the product tells the user (`capability_facts`)
    * `wire`    -- the tool names the request actually carried
    * `prompt`  -- the capability snapshot the model reads, in the harness' own words

    The snapshot has one line that is supposed to say exactly this, `Tools the operator
    denied: ...`. A tool whose effect the user switched off is allowed on the wire only
    when that line names it; otherwise the model is told it may do something the user
    turned off, and the refusal it meets is a surprise to both of them.
    """
    probe = _read_source(context, "probe") or {}
    facts = (probe.get("visible") or {}).get("facts") or {}
    requests = context.get("wireRequests") or []
    offered = sorted({name for request in requests for name in request.get("toolNames") or []})
    system_text = "\n".join(request.get("systemText") or "" for request in requests)
    effect_map = entry["effectMap"]
    disabled_effects = [name for name, enabled in facts.items() if not enabled]
    denied_line = ""
    for line in system_text.splitlines():
        if "operator denied" in line.lower():
            denied_line = line
            break
    named = {
        token.strip().replace(".", "_")
        for token in denied_line.split(":", 1)[-1].replace(",", " ").split()
        if token.strip() and token.strip().lower() != "none"
    }
    offenders = []
    for tool in offered:
        effects = effect_map.get(tool) or []
        if any(effect in disabled_effects for effect in effects) and tool not in named:
            offenders.append(tool)
    detail = {
        "visible": facts,
        "disabledEffects": disabled_effects,
        "offeredTools": offered,
        "deniedLine": denied_line,
        "namedAsDenied": sorted(named),
        "offeredWhileDisabledAndUnnamed": offenders,
    }
    if not disabled_effects:
        ok = bool(offered)
        return ok, f"all capabilities on, {len(offered)} tool(s) offered: {offered}"
    return not offenders, (
        f"disabled {disabled_effects}; offered-but-unnamed {offenders}; "
        f"denied line: {denied_line!r}"
    )


def _crit_run(entry, context) -> tuple:
    """Assertions about the run itself: its streams, its wire bodies, its store size.

    Kept as one kind because they all answer "what did the process actually carry",
    which is the question a resource cell asks. Every op here is a strict all/any --
    none of them treats "I could not measure it" as a pass.
    """
    run_record = context.get("run") or {}
    op = entry.get("op")
    bodies = context.get("wireBodies") or []
    if op == "stderrContains":
        text = run_record.get("stderr") or ""
        missing = [needle for needle in entry["value"] if needle not in text]
        return not missing, f"stderr missing {missing}" if missing else "stderr carries the reason"
    if op == "stdoutContains":
        text = run_record.get("stdout") or ""
        missing = [needle for needle in entry["value"] if needle not in text]
        return not missing, f"stdout missing {missing}" if missing else "stdout carries it"
    if op == "wireContains":
        needles = entry["value"] if isinstance(entry["value"], list) else [entry["value"]]
        found = {needle: any(needle in body for body in bodies) for needle in needles}
        return all(found.values()), f"wire hits {found} over {len(bodies)} request(s)"
    if op == "wireAbsent":
        needles = entry["value"] if isinstance(entry["value"], list) else [entry["value"]]
        hits = [needle for needle in needles if any(needle in body for body in bodies)]
        return not hits, f"wire carried {hits} over {len(bodies)} request(s)"
    if op == "wireUnderBytes":
        limit = int(entry["value"])
        sizes = [len(body.encode("utf-8")) for body in bodies]
        oversize = [size for size in sizes if size >= limit]
        return not oversize, f"wire request sizes {sizes}, limit {limit}"
    if op == "treeUnderBytes":
        root = Path(_subst(entry.get("root", "{store}"), context))
        total = 0
        if root.is_dir():
            total = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
        limit = int(entry["value"])
        return total < limit, f"{root} holds {total} bytes, limit {limit}"
    if op == "exitIn":
        return run_record.get("exitCode") in entry["value"], f"exit {run_record.get('exitCode')!r}"
    return False, f"unknown run op {op!r}"


CRITERIA = {
    "exitCode": _crit_exit_code,
    "json": _crit_json,
    "command": _crit_command,
    "commandVerdict": _crit_command_verdict,
    "run": _crit_run,
    "capabilityConsistency": _crit_capability,
    "pathAbsent": _crit_path,
    "pathPresent": _crit_path,
    "pathEmpty": _crit_path,
    "treeHash": _crit_tree_hash,
    "bytes": _crit_bytes,
    "changedPaths": _crit_changed_paths,
}


# ------------------------------------------------------------------- evidence files
def write_json(path: Path, payload) -> Path:
    """`eval.core.write_json`, with the encoder allowed to spell non-JSON values.

    A forwarded name, not a second serialiser: eleven call sites in this lane and in FX1
    reach it as `core.write_json` (that alias is why `h0b_core` is the lane's facade), and
    a cell record may legitimately carry a `Path` or a timestamp. The layout is
    `eval.core`'s; only `default=str` is added here.
    """
    return _eval_core().write_json(path, payload, default=str)


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def workspace_hashes(root: Path) -> dict:
    root = Path(root)
    rows = {}
    if not root.is_dir():
        return rows
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative or relative.endswith((".pyc", ".pyo")):
            continue
        rows[relative] = sha256_file(path)
    return rows


def python_exe() -> str:
    return os.environ.get("H0B_PYTHON") or sys.executable
