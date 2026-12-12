"""Paired same-task comparison: two systems, one verifier, interleaved.

`eval compare` diffs two runs of the **same** runner: it answers "did this cell move between
two builds of one system". D9 asks a different question — "is this system in the same league
as that one" — and a diff between two separate runs cannot answer it, because those two runs
were never asked the same task and were never graded by the same judge. This module is that
comparison, and the rules it enforces are the ways a two-system comparison lies:

* **Interleaved, not sequential** (`schedule`). Running every chain of A and only then every
  chain of B lands all the drift — machine load, a rate limit that eases, a provider having a
  bad hour — on one arm, and the difference reads as a capability gap. Each repeat block runs
  both arms of a chain back to back, and the order swaps every repeat (ABBA), so the half of
  the pairs that would flatter A is cancelled by the half that would flatter B. The order is
  written into the result: a reader never has to infer it.
* **Isolated** (`_run_arm`, `_evidence_digest`). Every arm gets its own home, working
  directory and artefact directory inside its own run directory, and its environment is built
  rather than inherited so no path in it belongs to the other arm. Three facts make that
  checkable instead of promised: the second arm's run must leave the first arm's evidence
  byte-identical (`siblingUntouched`), the verifier is handed no path under the other arm's
  roots (`verifierForbiddenPaths`), and a canary file planted in the sibling's home leaks its
  nonce into any verdict that read across (`canary.inVerdict`). A run that fails any of them
  is thrown out as `infra` — a comparison whose isolation evidence is broken is not evidence.
* **One verifier, one criteria document** (`_judge`). Both arms are graded by the same script,
  invoked the same way, against the criteria file written once per chain. The verdict is read
  from the verifier's own JSON and normalised by `verify.normalize_status`, so a status this
  module does not recognise is never a pass. `verify.py` is reused, never re-implemented and
  never re-interpreted.
* **A ceiling ends a run; it does not end a task** (`classify`). Each chain declares an HTTP
  attempt ceiling and a wall clock. Hitting either is `exhausted`, reported separately from
  `failed`: "ran out of budget" and "answered wrong" are different findings, and one total
  that mixes them hides whichever one is the actual problem.

Cost is a fifth kind of lie this module refuses. A chain declares `priceSource`/`asOf`/
`currency`/`unit`/`amount`; a run with no declared price, or a price and no reported usage,
records `unknown` — never 0, because 0 is a number that sums into a total that looks measured.

What three repeats are: a **diagnostic**. `verify.MIN_JUDGED` (20 judged runs per arm) is the
statistical gate and nothing here claims otherwise. `compare_results` states that in its own
payload, in words, so a table quoted out of it cannot lose the sentence.

Shapes this module reads, all of them declared in the manifest:

    <run>/artifact/attempts.jsonl    one JSON object per HTTP attempt; the line count is
                                     the attempt count. No file, no ceiling evidence: `infra`
    <run>/artifact/usage.json        {"requests": n, "inputTokens": n, "outputTokens": n}
    <verdict path>                   {"status": <one of verify.STATUSES>, "failedCriteria":
                                     [...], "reason": "..."} written by the verifier

The result is one JSON document (`<out>/paired-result.json`): every chain, every system,
every repeat, with verdict, attempts, wall clock, cost, failure class and isolation
evidence. `compare_results` turns it into the gap diagnosis `xtask eval compare --paired`
prints.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import bundle, core, pool, verify

#: The manifest version this module reads. A manifest naming another one is refused, because
#: "the schema grew a field" and "the reader knows what that field means" are different facts.
PAIRED_VERSION = "eval-paired-1"

#: The two arms, in the order a first repeat runs them. Named, never positional: every record
#: says which system it belongs to, so no reader has to remember that "the first one" is A.
SYSTEMS = ("baseline", "candidate")

#: Outcomes a single run may end in. `exhausted` and `failed` are deliberately distinct.
PASSED = "passed"
FAILED = "failed"
EXHAUSTED = "exhausted"
UNJUDGED = "unjudged"
INFRA = "infra"
OUTCOMES = (PASSED, FAILED, EXHAUSTED, UNJUDGED, INFRA)

#: Failure classes the report aggregates by. `task` is the system's answer; `handling` is how
#: the run ended without an answer; `infra` is the harness, the launch or the verifier.
FAILURE_CLASSES = ("task", "handling", "infra")

#: Where a run's own evidence lands, relative to its artefact directory.
ATTEMPTS_FILE = "attempts.jsonl"
USAGE_FILE = "usage.json"

#: Planted in the sibling arm's home before each verdict, to make a cross-reading verifier
#: visible. Nothing schedules it, so its presence is evidence and its nonce is a fingerprint.
CANARY_FILE = "paired-canary.txt"

#: Price units a chain may declare, and the usage field each one multiplies.
COST_UNITS = {"per-request": "requests", "per-million-tokens": "tokens"}

#: Hard ceilings a manifest may not exceed: a chain that can burn 500 requests is a spend
#: nobody budgeted for, and the refusal happens before the first request leaves the machine.
CEILING_LIMITS = {"attemptCeiling": 50, "wallClockMs": 3_600_000}
CEILING_FLOORS = {"attemptCeiling": 1, "wallClockMs": 1000}

#: Repeats are a diagnostic knob, not a statistical one. Asking this module for 20 repeats
#: would be asking it to carry a claim it cannot carry (and nobody can afford 20x2 real runs
#: inside one acceptance).
MAX_REPEATS = 5
DEFAULT_REPEATS = 3

#: How long the verifier gets when the manifest does not say. A verifier that hangs is an
#: infrastructure fact, not a verdict, so it is bounded like everything else here.
DEFAULT_VERIFIER_TIMEOUT = 300.0

#: A placeholder that means "this chain is still an example". A manifest carrying it is
#: schema-checked but never run: a comparison against placeholder tasks measures nothing.
PLACEHOLDER = "待填"

#: The sentence every paired comparison carries. It is in the payload, not in a report
#: around the payload, because the payload is what gets quoted.
REPEAT_NOTE = (
    "{repeats} 次重复只是差距诊断，不构成统计结论；统计门是每臂 {gate} 次判定"
    "（eval/verify.py 的 MIN_JUDGED），本次每臂最多 {judged} 次判定。"
)

_AS_OF = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: Placeholders a launch template may use. Anything else is a typo that must fail loudly:
#: an unknown placeholder expanded to an empty string is a run against the wrong path.
PLACEHOLDERS = ("python", "eval", "out", "chain", "task", "system", "repeat",
                "artifact", "home", "work", "verdict", "criteria", "config",
                "attemptCeiling", "wallClockMs")

#: Where a suite names the two files the design (FEIYU §16.5) puts beside this runner: the
#: arm profile and the external grader. Both are optional keys, because a manifest that
#: spells its own arms and its own verifier stays exactly as usable as it was.
PROFILE_KEY = "profile"
GRADING_KEY = "grading"

#: The version of the grading manifest this module reads. A grader written to another
#: contract is refused for the same reason a manifest of another version is: "the file
#: loaded" and "I know what its fields mean" are different facts.
GRADING_VERSION = "eval-grading-1"

#: The grading manifest's default verifier entry, and where its files live when a suite
#: names the directory but not the manifest.
GRADING_MANIFEST = "grading/manifest.json"


class PairedError(RuntimeError):
    """The paired manifest cannot be run as written. Never a verdict about a system."""


# --------------------------------------------------------------------------- manifest
def _resolve_asset(value) -> Path:
    """A path from the manifest, resolved the way suite scripts are: under `eval/` first."""
    candidate = Path(str(value))
    if candidate.is_absolute():
        return candidate
    for root in (pool.EVAL_ROOT, pool.REPO_ROOT):
        if (root / candidate).is_file():
            return root / candidate
    return pool.EVAL_ROOT / candidate


def _resolve_launch_file(value, root) -> Path:
    """Where a launch's `script` lives: under `root` when one is named, else `eval/`-first."""
    candidate = Path(str(value))
    if candidate.is_absolute() or root is None:
        return candidate if candidate.is_absolute() else _resolve_asset(value)
    return Path(root) / candidate


def _unknown_placeholders(text) -> list:
    return sorted({match.group(1) for match in _PLACEHOLDER_RE.finditer(str(text))}
                  - set(PLACEHOLDERS))


def _validate_launch(where: str, entry, *, require_paths: bool,
                     root: Path | None = None) -> list:
    """`command` or `script`, one of them, plus string `args` and `env`.

    A template that names a placeholder this runner does not have is a schema problem, not a
    surprise at launch: `{taks}` expanding to nothing would point a system at a wrong path and
    the run would be reported as that system's failure.

    `root` is where a relative `script` lives (a grading manifest resolves its verifiers
    next to itself); without one, scripts resolve the way suite scripts do, under `eval/`.
    `installed: false` says "this arm is declared but not present on this machine" — the
    paths are then not required to exist, because a missing install is an environment fact
    and not a broken file; `run` refuses those arms by name instead of launching nothing.
    """
    problems = []
    if not isinstance(entry, dict):
        return [f"{where}: must be an object"]
    installed = entry.get("installed", True)
    if not isinstance(installed, bool):
        problems.append(f"{where}.installed: {installed!r} is not true/false")
        installed = True
    has_command, has_script = "command" in entry, "script" in entry
    if has_command == has_script:
        problems.append(
            f"{where}: declare exactly one of `command` (a launch template) or `script` "
            "(a python file); a launch with neither or both has no defined argv")
    if has_command:
        command = entry.get("command")
        if (not isinstance(command, list) or not command
                or not all(isinstance(item, str) and item.strip() for item in command)):
            problems.append(f"{where}.command: must be a non-empty list of strings")
        else:
            unknown = sorted({name for item in command for name in _unknown_placeholders(item)})
            if unknown:
                problems.append(f"{where}.command: unknown placeholder(s) {unknown}")
            if (require_paths and installed and not _PLACEHOLDER_RE.search(command[0])
                    and not Path(command[0]).is_file()):
                problems.append(f"{where}.command[0]: {command[0]} does not exist")
    if has_script:
        script = entry.get("script")
        if not isinstance(script, str) or not script.strip():
            problems.append(f"{where}.script: must be a non-empty string")
        elif _unknown_placeholders(script):
            problems.append(
                f"{where}.script: unknown placeholder(s) {_unknown_placeholders(script)}")
        elif require_paths and installed and not _PLACEHOLDER_RE.search(script) \
                and not _resolve_launch_file(script, root).is_file():
            problems.append(f"{where}.script: {script} does not exist")
    args = entry.get("args")
    if args is not None:
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            problems.append(f"{where}.args: must be a list of strings")
        else:
            unknown = sorted({name for item in args for name in _unknown_placeholders(item)})
            if unknown:
                problems.append(f"{where}.args: unknown placeholder(s) {unknown}")
    env = entry.get("env")
    if env is not None:
        if (not isinstance(env, dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
            problems.append(f"{where}.env: must be an object of string values")
        else:
            unknown = sorted({name for value in env.values()
                              for name in _unknown_placeholders(value)})
            if unknown:
                problems.append(f"{where}.env: unknown placeholder(s) {unknown}")
    config = entry.get("config")
    if config is not None:
        if not isinstance(config, str) or not config.strip():
            problems.append(f"{where}.config: must be a non-empty string")
        elif _unknown_placeholders(config):
            problems.append(
                f"{where}.config: unknown placeholder(s) {_unknown_placeholders(config)}")
        elif (require_paths and installed and not _PLACEHOLDER_RE.search(config)
              and not _resolve_asset(config).is_file()):
            problems.append(f"{where}.config: {config} does not exist")
    return problems


def _validate_price(where: str, price) -> list:
    """A price is four facts about where the number came from, and the number."""
    if not isinstance(price, dict):
        return [f"{where}: must be an object (or omitted, which records cost as unknown)"]
    problems = []
    for key in ("priceSource", "asOf", "currency", "unit", "amount"):
        if key not in price:
            problems.append(
                f"{where}: missing {key}; a price without {key} cannot be re-checked later")
    source = price.get("priceSource")
    if source is not None and (not isinstance(source, str) or not source.strip()):
        problems.append(f"{where}.priceSource: must be a non-empty string")
    as_of = price.get("asOf")
    if as_of is not None and (not isinstance(as_of, str) or not _AS_OF.match(as_of)):
        problems.append(f"{where}.asOf: {as_of!r} is not a YYYY-MM-DD date")
    currency = price.get("currency")
    if currency is not None and (not isinstance(currency, str)
                                 or not _CURRENCY.match(currency)):
        problems.append(f"{where}.currency: {currency!r} is not a three-letter currency code")
    unit = price.get("unit")
    if unit is not None and unit not in COST_UNITS:
        problems.append(f"{where}.unit: {unit!r} is not one of {sorted(COST_UNITS)}")
    amount = price.get("amount")
    if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float))
                               or amount < 0):
        problems.append(f"{where}.amount: {amount!r} is not a non-negative number")
    return problems


def _validate_chain(index: int, chain) -> list:
    where = f"chains[{index}]"
    if not isinstance(chain, dict):
        return [f"{where}: must be an object"]
    problems = []
    chain_id = chain.get("chainId")
    if not isinstance(chain_id, str) or not chain_id.strip():
        problems.append(f"{where}: chainId must be a non-empty string")
    task = chain.get("task")
    if not isinstance(task, str) or not task.strip():
        problems.append(f"{where}: task must state the task; an empty task is not a task")
    criteria = chain.get("criteria")
    if (not isinstance(criteria, list) or not criteria
            or not all(isinstance(item, str) and item.strip() for item in criteria)):
        problems.append(
            f"{where}.criteria: must be a non-empty list of strings; a chain with no "
            "criteria is a task nobody stated how to grade")
    for key in ("attemptCeiling", "wallClockMs"):
        value = chain.get(key)
        if value is None:
            problems.append(
                f"{where}: missing {key}; an unstated ceiling is an unbounded spend")
        elif isinstance(value, bool) or not isinstance(value, int):
            problems.append(f"{where}.{key}: {value!r} is not an integer")
        elif value < CEILING_FLOORS[key]:
            problems.append(f"{where}.{key}: {value} is below the floor {CEILING_FLOORS[key]}")
        elif value > CEILING_LIMITS[key]:
            problems.append(
                f"{where}.{key}: {value} exceeds the hard ceiling {CEILING_LIMITS[key]}; "
                "raise the limit in eval/paired.py deliberately, not in a manifest")
    price = chain.get("price")
    if price is not None:
        problems.extend(_validate_price(f"{where}.price", price))
    return problems


def _validate_systems(systems, *, require_paths: bool, prefix: str = "systems") -> list:
    """The two arms: both present, neither invented, each a launch that can be expanded."""
    if not isinstance(systems, dict) or not systems:
        return [f"{prefix}: must be a non-empty object"]
    problems = []
    for name in SYSTEMS:
        if name not in systems:
            problems.append(f"{prefix}: missing the {name!r} arm; a comparison needs both")
    for name in sorted(set(systems) - set(SYSTEMS)):
        problems.append(f"{prefix}: {name!r} is not one of {list(SYSTEMS)}")
    for name, entry in systems.items():
        problems.extend(_validate_launch(f"{prefix}.{name}", entry,
                                         require_paths=require_paths))
    return problems


def validate(manifest, *, require_paths: bool | None = None) -> list:
    """Every reason this manifest cannot be run as written, as strings. Empty means usable.

    `require_paths` defaults to "yes, unless the manifest is still an example": a manifest
    that still reads `待填` is a template and is not expected to point at scripts that exist
    yet, but the moment its tasks are filled every declared path must be there. Structural
    problems (missing fields, an over-limit ceiling) are problems either way — a template is
    still not allowed to be a template of a broken schema.
    """
    if not isinstance(manifest, dict):
        return ["manifest: not a JSON object"]
    if require_paths is None:
        require_paths = not placeholders(manifest)
    problems = []
    for key in ("pairedId", "systems", "verifier", "chains"):
        if key not in manifest:
            problems.append(f"manifest: missing {key}")
    version = manifest.get("specVersion")
    if version is not None and version != PAIRED_VERSION:
        problems.append(
            f"specVersion: {version!r} is not {PAIRED_VERSION!r}; this reader cannot promise "
            "it knows what a different version's fields mean")
    repeats = manifest.get("repeats", DEFAULT_REPEATS)
    if isinstance(repeats, bool) or not isinstance(repeats, int):
        problems.append(f"repeats: {repeats!r} is not an integer")
    elif not 1 <= repeats <= MAX_REPEATS:
        problems.append(
            f"repeats: {repeats} is outside 1..{MAX_REPEATS}; repeats here are a diagnostic "
            f"and the statistical gate is {verify.MIN_JUDGED} judged runs per arm")

    systems = manifest.get("systems")
    problems.extend(_validate_systems(systems, require_paths=require_paths))
    systems = systems if isinstance(systems, dict) else {}

    verifier = manifest.get("verifier")
    if verifier is not None:
        problems.extend(_validate_launch("verifier", verifier, require_paths=require_paths))
    if isinstance(verifier, dict):
        timeout = verifier.get("timeoutSeconds", DEFAULT_VERIFIER_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            problems.append(f"verifier.timeoutSeconds: {timeout!r} is not a positive number")

    chains = manifest.get("chains")
    if not isinstance(chains, list) or not chains:
        problems.append("manifest.chains: must be a non-empty list of chains")
        chains = []
    seen = set()
    for index, chain in enumerate(chains):
        problems.extend(_validate_chain(index, chain))
        chain_id = (chain or {}).get("chainId")
        if chain_id in seen:
            problems.append(f"chains[{index}]: duplicate chainId {chain_id!r}")
        seen.add(chain_id)
    return problems


def placeholders(manifest) -> list:
    """Chain ids (or `<systems>`/`<verifier>`) that still read `待填`."""
    found = [
        chain.get("chainId")
        for chain in (manifest.get("chains") or [])
        if isinstance(chain, dict) and PLACEHOLDER in json.dumps(chain, ensure_ascii=False)
    ]
    for where in ("systems", "verifier"):
        block = manifest.get(where)
        if block is not None and PLACEHOLDER in json.dumps(block, ensure_ascii=False):
            found.append(f"<{where}>")
    return found


def missing_arms(manifest) -> list:
    """Arms declared `installed: false` — present in the config, absent from this machine.

    The distinction the whole profile rests on: "the file is complete" and "both systems are
    installed here" are different facts, and only the second one stops a comparison. A
    profile may therefore be complete (and `validate` green) on a machine that has neither
    the other system nor its binary; `run` refuses by name instead of launching nothing.
    """
    found = []
    for name in SYSTEMS:
        entry = (manifest.get("systems") or {}).get(name) or {}
        if isinstance(entry, dict) and entry.get("installed") is False:
            where = (entry.get("command") or entry.get("script") or [""])[0]
            found.append({"system": name, "path": str(where),
                          "label": entry.get("label")})
    return found


def load_manifest(path, *, overrides=None) -> dict:
    """Read and validate. A manifest with any problem is refused, not partially used.

    Three sources, one document: the suite says what is asked, `profile` says where the two
    arms live, `grading` says who judges. Each is optional and each is namespaced — a suite
    that spells its own `systems`/`verifier` keeps working byte-for-byte, and a suite that
    names both sources for the same thing is refused rather than silently preferring one.
    """
    path = Path(path)
    if not path.is_file():
        raise PairedError(f"paired manifest {path} does not exist")
    try:
        raw = core.read_json(path)
    except (OSError, ValueError) as error:
        raise PairedError(f"paired manifest {path} is not JSON: {error}") from error
    merged, problems = audit(_apply_overrides(raw, overrides))
    if problems:
        raise PairedError(f"{path.name}: " + "; ".join(problems))
    return merged


def _apply_overrides(raw, overrides) -> dict:
    """A CLI `--profile`/`--grading` replaces the suite's own block for that one source.

    Only these two keys can be overridden, and the block they replace is dropped rather than
    merged: "the arms came from here, not there" is a fact a result has to be able to state,
    and two half-documents combined would state neither.
    """
    if not overrides or not isinstance(raw, dict):
        return raw
    merged = dict(raw)
    for key, value in overrides.items():
        if value is None:
            continue
        merged.pop({"profile": "systems", "grading": "verifier"}.get(key, key), None)
        merged[key] = str(value)
    return merged


def audit(raw) -> tuple:
    """`(merged document, every problem)`. The checks `load_manifest` refuses on, as strings.

    One reader for both doors: `run` raises on the first problem it finds here, and
    `validate --profile/--grading` prints the same list. A second set of checks for the CLI
    is how a "validate says ok" and a "run says no" appear a week apart.
    """
    if not isinstance(raw, dict):
        return {}, ["manifest: not a JSON object"]
    problems = []
    merged = dict(raw)

    profile_ref = raw.get(PROFILE_KEY)
    if profile_ref is not None:
        if "systems" in raw:
            problems.append(f"declares both `systems` and `profile` ({profile_ref!r}); two "
                            "sources for the same two arms is an ambiguity, not an order")
        else:
            try:
                profile_path = _resolve_manifest_file(profile_ref)
                profile = read_profile(profile_path)
            except PairedError as error:
                problems.append(str(error))
            else:
                merged["systems"] = profile["systems"]
                merged["profilePath"] = str(profile_path)

    grading_ref = raw.get(GRADING_KEY)
    if grading_ref is not None:
        if "verifier" in raw:
            problems.append("declares both `verifier` and `grading`; the grader is one "
                            "process, named once")
        else:
            try:
                grading = read_grading(grading_ref)
            except PairedError as error:
                problems.append(str(error))
            else:
                merged["verifier"] = grading["verifier"]
                merged["gradingPath"] = str(grading["manifest"])

    problems.extend(validate(merged))
    return merged, problems


# --------------------------------------------------------------------------- profile
def _resolve_manifest_file(value) -> Path:
    """A path a suite names (`profiles/paired.json`, `grading/`): `eval/` first, then repo."""
    candidate = Path(str(value))
    if candidate.is_absolute():
        return candidate
    for root in (pool.EVAL_ROOT, pool.REPO_ROOT):
        if (root / candidate).exists():
            return root / candidate
    return pool.EVAL_ROOT / candidate


def validate_profile(profile) -> list:
    """Every reason this file cannot serve as the two arms, as strings."""
    if not isinstance(profile, dict):
        return ["profile: not a JSON object"]
    problems = []
    if not str(profile.get("profileId") or "").strip():
        problems.append("profile: missing profileId; a profile nobody can name is a file")
    version = profile.get("specVersion")
    if version is not None and version != PAIRED_VERSION:
        problems.append(
            f"profile.specVersion: {version!r} is not {PAIRED_VERSION!r}; the arms are read "
            "by the same reader as the manifest and must speak its version")
    problems.extend(_validate_systems(profile.get("systems"), require_paths=True,
                                      prefix="profile.systems"))
    return problems


def read_profile(path) -> dict:
    """Read and validate one arm profile. A profile with any problem is not half-used."""
    path = Path(path)
    if not path.is_file():
        raise PairedError(f"paired profile {path} does not exist")
    try:
        raw = core.read_json(path)
    except (OSError, ValueError) as error:
        raise PairedError(f"paired profile {path} is not JSON: {error}") from error
    problems = validate_profile(raw)
    if problems:
        raise PairedError(f"{path.name}: " + "; ".join(problems))
    return raw


# --------------------------------------------------------------------------- grading
def _grading_root(value) -> tuple:
    """`(verifierRoot, manifest path)` from a suite's `grading` block, a directory or a file."""
    if isinstance(value, dict):
        root = _resolve_manifest_file(value.get("verifierRoot") or "grading/")
        manifest = value.get("manifest") or GRADING_MANIFEST
        manifest_path = Path(str(manifest))
        if not manifest_path.is_absolute():
            manifest_path = _resolve_manifest_file(manifest)
            if not manifest_path.exists():
                manifest_path = Path(root) / str(manifest)
        return root, manifest_path
    path = _resolve_manifest_file(value)
    if path.is_dir():
        return path, path / "manifest.json"
    return path.parent, path


def validate_grading(grading, *, root) -> list:
    """Every reason this grading manifest cannot grade anything, as strings.

    The grader's own contract is a document, and a contract nobody can read is not one, so
    its presence is part of the schema rather than a comment in a report.
    """
    if not isinstance(grading, dict):
        return ["grading: not a JSON object"]
    problems = []
    version = grading.get("gradingVersion")
    if version != GRADING_VERSION:
        problems.append(
            f"grading.gradingVersion: {version!r} is not {GRADING_VERSION!r}; a grader this "
            "reader does not know is not a grader it can promise to interpret")
    contract = grading.get("contract")
    if not isinstance(contract, str) or not contract.strip():
        problems.append("grading.contract: missing; the verifier contract is a file, not a "
                        "sentence in a report")
    elif not (Path(root) / contract).is_file():
        problems.append(f"grading.contract: {contract} does not exist under {root}")
    verifiers = grading.get("verifiers")
    if not isinstance(verifiers, dict) or not verifiers:
        problems.append("grading.verifiers: must be a non-empty object")
        verifiers = {}
    for name, entry in verifiers.items():
        problems.extend(_validate_launch(f"grading.verifiers.{name}", entry,
                                         require_paths=True, root=root))
    default = grading.get("default")
    if not isinstance(default, str) or default not in verifiers:
        problems.append(
            f"grading.default: {default!r} is not one of {sorted(verifiers)}; a manifest "
            "that names no usable grader would grade nothing and call it a pass")
    return problems


def read_grading(value) -> dict:
    """Read a grading manifest (a block, a directory or a path) and name the one verifier.

    Returns `{"manifest", "root", "document", "verifier"}`, where `verifier` is already a
    launch `paired.py` can expand — one process, started after the system is gone. The
    grading logic itself stays in that process and is never imported here.
    """
    root, manifest_path = _grading_root(value)
    if not manifest_path.is_file():
        raise PairedError(f"grading manifest {manifest_path} does not exist")
    try:
        raw = core.read_json(manifest_path)
    except (OSError, ValueError) as error:
        raise PairedError(f"grading manifest {manifest_path} is not JSON: {error}") from error
    problems = validate_grading(raw, root=root)
    if problems:
        raise PairedError(f"{manifest_path.name}: " + "; ".join(problems))
    chosen = (value or {}).get("verifier") if isinstance(value, dict) else None
    chosen = chosen or raw.get("default")
    entry = (raw.get("verifiers") or {}).get(chosen) or {}
    verifier = {
        "label": entry.get("label"),
        "grading": chosen,
        "script": str(_resolve_launch_file(entry.get("script"), root)),
        "args": list(entry.get("args") or []),
        "timeoutSeconds": entry.get("timeoutSeconds", DEFAULT_VERIFIER_TIMEOUT),
    }
    return {"manifest": manifest_path, "root": Path(root), "document": raw,
            "verifier": verifier}


# --------------------------------------------------------------------------- schedule
def schedule(chain_ids, systems=SYSTEMS, repeats: int = DEFAULT_REPEATS) -> list:
    """One entry per planned run: interleaved inside a repeat, ABBA across repeats.

    Repeat 1 runs baseline then candidate for every chain; repeat 2 runs them the other way
    round; repeat 3 agrees with repeat 1. The point is not variety, it is cancellation: if
    the machine, the network or the provider gets slower through the session, the first arm
    paid for it in half the blocks and the second arm paid for it in the other half.
    """
    if not 1 <= int(repeats) <= MAX_REPEATS:
        raise PairedError(f"repeats {repeats} is outside 1..{MAX_REPEATS}")
    entries = []
    for repeat in range(1, int(repeats) + 1):
        arms = list(systems) if repeat % 2 else list(reversed(list(systems)))
        for chain_id in chain_ids:
            for system in arms:
                entries.append({"order": len(entries) + 1, "chainId": chain_id,
                                "system": system, "repeat": repeat})
    return entries


# --------------------------------------------------------------------------- paths
def run_paths(out_dir, chain_id: str, system: str, repeat: int) -> dict:
    """Every directory one arm owns. Disjoint from every other arm's, by construction."""
    run_dir = Path(out_dir) / "runs" / chain_id / system / f"r{repeat}"
    return {
        "run": run_dir,
        "home": run_dir / "home",
        "work": run_dir / "work",
        "artifact": run_dir / "artifact",
        "verifierHome": run_dir / "verifier" / "home",
        "verifierWork": run_dir / "verifier" / "work",
        "log": run_dir / "program.log",
        "verifierLog": run_dir / "verifier.log",
        "attempts": run_dir / "artifact" / ATTEMPTS_FILE,
        "usage": run_dir / "artifact" / USAGE_FILE,
    }


def _evidence_digest(run_dir) -> str:
    """One digest over an arm's evidence roots: its home, its workspace, its artefact.

    Missing roots hash as `absent`, so "nothing was there" and "the same thing is still
    there" are different digests and a later run cannot inherit an earlier one's silence.
    """
    return core.fingerprint_of(run_dir, paths=["artifact", "home", "work"])


def _path_parts(value) -> tuple:
    """A path as `(anchor, segments)`, with separators, `.` and `..` normalised away.

    No filesystem access on purpose. `realpath` would resolve symlinks and junctions — which
    changes what this predicate says about a path that is spelled through a link, and it
    *raises* `OSError` for a path the process may not inspect (it did, on an inherited
    variable whose directory was stale). A path here may not exist yet, so the comparison is
    made on the spelling it was handed, normalised only as text. Case is left alone for the
    same reason: `C:\\a` and `c:\\a` are the same directory to win32 and two different strings
    to this function, which is what the previous implementation did.
    """
    anchor, tail = os.path.splitdrive(os.path.normpath(str(value)))
    return anchor, [part for part in re.split(r"[\\/]+", tail) if part]


def _under_any(value, roots) -> bool:
    """True when `value` is one of `roots`, or lives *inside* one of them.

    Ownership is ancestry, not text. `.../r1` is a prefix of `.../r10` without being its
    parent, so asking whether the root's text occurs in the path hands the tenth repeat's
    files to the first repeat's arm; in the other direction a variable naming
    `<sibling>/home-extra` reads as a variable naming `<sibling>/home` and is stripped as a
    leak that never happened. Segments are compared instead, so a root covers exactly its own
    subtree and nothing that merely spells the same way.
    """
    if not str(value):
        return False
    anchor, segments = _path_parts(value)
    for root in roots:
        if not str(root):
            continue  # an empty root would claim every path
        root_anchor, root_segments = _path_parts(root)
        if root_anchor != anchor:
            continue  # another drive is never below this root
        if segments[:len(root_segments)] == root_segments:
            return True
    return False


def _env_parts(value) -> list:
    """One environment variable's value as the paths it can name: `PATH`-like values hold many."""
    parts = [part for part in str(value).split(os.pathsep) if part]
    return parts or [value]


# --------------------------------------------------------------------------- cost
def cost_of(price, usage) -> dict:
    """One arm's cost, or `unknown` — which is never 0.

    Two facts are needed and neither is guessed: a declared unit price, and the run's own
    reported usage. A missing price, a missing usage file and a usage file without the field
    the unit needs are three different unknowns, and each says which one it is. Recording
    `0.0` for any of them would create a total that sums and averages and looks measured.
    """
    record = {
        "status": "unknown",
        "amount": None,
        "priceSource": (price or {}).get("priceSource"),
        "asOf": (price or {}).get("asOf"),
        "currency": (price or {}).get("currency"),
        "unit": (price or {}).get("unit"),
        "reason": None,
    }
    if not price:
        record["reason"] = "the chain declares no price; an unpriced spend is unknown, not 0"
        return record
    if usage is None:
        record["reason"] = (f"the run wrote no {USAGE_FILE}; price x nothing is unknown, not 0")
        return record
    unit = price.get("unit")
    if unit == "per-request":
        quantity = usage.get("requests")
    elif unit == "per-million-tokens":
        tokens_in, tokens_out = usage.get("inputTokens"), usage.get("outputTokens")
        quantity = (None if tokens_in is None and tokens_out is None
                    else ((tokens_in or 0) + (tokens_out or 0)) / 1_000_000)
    else:
        record["reason"] = f"price unit {unit!r} is not one of {sorted(COST_UNITS)}"
        return record
    if quantity is None:
        record["reason"] = (
            f"{USAGE_FILE} reports no {COST_UNITS.get(unit, 'usage')} for unit {unit!r}; "
            "a price with nothing to multiply is unknown, not 0")
        return record
    amount = price.get("amount")
    if amount is None:
        record["reason"] = "the chain declares a unit price with no amount"
        return record
    record["status"] = "known"
    record["amount"] = round(float(amount) * float(quantity), 6)
    return record


def sum_cost(rows) -> dict:
    """A total that refuses to hide its unknown runs.

    `partial` when some runs could not be priced: the sum is then a floor, and the count of
    runs it excludes travels with it. Two currencies are not summed at all.
    """
    known = [row for row in rows
             if (row or {}).get("status") == "known"
             and isinstance(row.get("amount"), (int, float))
             and not isinstance(row.get("amount"), bool)]
    unknown = len(rows) - len(known)
    currencies = sorted({row.get("currency") for row in known if row.get("currency")})
    total = {
        "status": "unknown" if not known else ("partial" if unknown else "known"),
        "amount": None,
        "currency": currencies[0] if len(currencies) == 1 else None,
        "knownRuns": len(known),
        "unknownRuns": unknown,
        "currencies": currencies,
    }
    if len(currencies) > 1:
        total["status"] = "mixed"
        total["reason"] = "runs are priced in more than one currency; the sum would be fiction"
        return total
    if known:
        total["amount"] = round(sum(float(row["amount"]) for row in known), 6)
    return total


# --------------------------------------------------------------------------- outcomes
def classify(*, status, timed_out, attempts, attempt_ceiling, reason=None) -> tuple:
    """`(outcome, failureClass, why)` from the facts, in a fixed and deliberate order.

    The order is the point. A run the wall clock stopped is `exhausted` even if a partial
    artefact exists, because the run did not end where the task ends. A run that went past
    its attempt ceiling is `exhausted` rather than `failed` for the same reason: it did not
    answer, it ran out — and a comparison that scores "ran out" as "answered wrong" reports
    a capability gap where the real finding is a budget.
    """
    if status == verify.INFRA:
        return INFRA, "infra", reason or "the run could not be judged"
    if timed_out:
        return EXHAUSTED, "handling", "the wall clock stopped the run"
    if attempts is None:
        return INFRA, "infra", (
            f"the run wrote no {ATTEMPTS_FILE}, so its attempt ceiling cannot be checked")
    if attempts > attempt_ceiling:
        return EXHAUSTED, "handling", (
            f"{attempts} HTTP attempts against a ceiling of {attempt_ceiling}")
    if status == verify.PASS:
        return PASSED, None, reason
    if status == verify.FAIL:
        return FAILED, "task", reason or "the verifier rejected the artefact"
    if status in (verify.STALE, verify.SKIPPED):
        return UNJUDGED, "handling", reason or f"the run ended {status}"
    return UNJUDGED, "handling", reason or "no verdict was reached"


# --------------------------------------------------------------------------- launch
def _expand(template, mapping: dict) -> str:
    """Fill one template. An unknown placeholder raises; it never becomes an empty string."""
    def replace(match):
        key = match.group(1)
        if key not in mapping:
            raise PairedError(
                f"unknown placeholder {{{key}}} in {template!r}; known: {list(PLACEHOLDERS)}")
        return str(mapping[key])
    return _PLACEHOLDER_RE.sub(replace, str(template))


def _launch_argv(entry: dict, mapping: dict) -> list:
    command = entry.get("command")
    if command is not None:
        argv = [_expand(item, mapping) for item in command]
    else:
        argv = [sys.executable, str(_resolve_asset(_expand(entry["script"], mapping)))]
    return argv + [_expand(item, mapping) for item in entry.get("args") or []]


def _arm_env(home: Path, declared, mapping: dict, *, forbidden=()) -> tuple:
    """A home of its own, and no inherited variable that points into another arm.

    Environment variables are the way isolation leaks in practice — an inherited `HOME`, a
    `TMPDIR` shared between arms, a `PYTHONPATH` naming the other side's tree. The inherited
    value is dropped rather than copied, and the dropped names are reported back so the
    result can show what was taken away instead of implying nothing needed to be.
    """
    env = dict(os.environ)
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "TMPDIR", "TEMP", "TMP"):
        env.pop(key, None)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "TMPDIR": str(home / "tmp"),
        "TEMP": str(home / "tmp"),
        "TMP": str(home / "tmp"),
        "PYTHONIOENCODING": "utf-8",
    })
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    stripped = []
    for key, value in (declared or {}).items():
        env[str(key)] = _expand(value, mapping)
    for key in sorted(env):
        # A variable like PATH names several paths, so it is checked entry by entry; a value
        # that names one path is checked as one path.
        if any(_under_any(part, forbidden) for part in _env_parts(env[key])):
            stripped.append(key)
            del env[key]
    return env, stripped


def _launch(argv, *, cwd, env, timeout_seconds, log_path) -> dict:
    """One process, its exit code, and a log. No parsing of text to decide what happened."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [str(item) for item in argv]
    record = {"argv": argv, "exitCode": None, "timedOut": False, "started": True,
              "error": None, "seconds": 0.0, "stdout": "", "stderr": "", "log": str(log_path)}
    started = time.time()
    try:
        completed = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace",
                                   timeout=max(1.0, float(timeout_seconds)))
        record.update(stdout=completed.stdout, stderr=completed.stderr,
                      exitCode=completed.returncode)
    except subprocess.TimeoutExpired as expired:
        record["timedOut"] = True
        record["error"] = f"stopped at the wall clock ({float(timeout_seconds):g}s)"
        for key in ("stdout", "stderr"):
            value = getattr(expired, key, "") or ""
            record[key] = value if isinstance(value, str) else ""
    except OSError as error:
        record["started"] = False
        record["error"] = f"{argv[0]} could not be started: {error}"
    record["seconds"] = round(time.time() - started, 2)
    log_path.write_text(
        f"$ {' '.join(argv)}\nexit={record['exitCode']} timedOut={record['timedOut']}\n"
        f"--- stdout ---\n{record['stdout']}\n--- stderr ---\n{record['stderr']}\n",
        encoding="utf-8")
    return record


# --------------------------------------------------------------------------- evidence
def _count_attempts(artifact) -> int | None:
    """The attempt ledger's line count. `None` means the run did not report its attempts."""
    path = Path(artifact) / ATTEMPTS_FILE
    if not path.is_file():
        return None
    return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])


def _read_usage(artifact) -> dict | None:
    path = Path(artifact) / USAGE_FILE
    if not path.is_file():
        return None
    try:
        raw = core.read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    usage = {}
    for key in ("requests", "inputTokens", "outputTokens"):
        value = raw.get(key)
        usage[key] = (value if isinstance(value, int) and not isinstance(value, bool)
                      and value >= 0 else None)
    return usage


def _plant_canary(home: Path) -> dict:
    """A file in the other arm's home whose nonce must never appear in a verdict."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(16)
    path = home / CANARY_FILE
    path.write_text(nonce + "\n", encoding="utf-8")
    return {"path": str(path), "nonce": nonce, "sha256": core.sha256_file(path)}


def _judge(verifier: dict, *, mapping: dict, verdict_path: Path, home: Path, work: Path,
           log_path: Path, forbidden) -> dict:
    """Run the external verifier over one arm and read the verdict it wrote.

    The verifier is a separate process started after the system is gone — that ordering is
    the whole point, because a system's own summary is its claim and a claim that grades
    itself is not a verdict. Both arms go through this function unchanged, which is what
    "the same verifier" means here.
    """
    for path in (home, work):
        Path(path).mkdir(parents=True, exist_ok=True)
    verdict_path = Path(verdict_path)
    verdict_path.parent.mkdir(parents=True, exist_ok=True)
    if verdict_path.exists():
        verdict_path.unlink()
    argv = _launch_argv(verifier, mapping)
    env, stripped = _arm_env(home, verifier.get("env"), mapping, forbidden=forbidden)
    launch = _launch(argv, cwd=work, env=env,
                     timeout_seconds=float(verifier.get("timeoutSeconds")
                                           or DEFAULT_VERIFIER_TIMEOUT),
                     log_path=log_path)
    outcome = {
        "argv": launch["argv"],
        "exitCode": launch["exitCode"],
        "seconds": launch["seconds"],
        "timedOut": launch["timedOut"],
        "log": str(log_path),
        "verdictPath": str(verdict_path),
        "strippedEnv": stripped,
        "forbiddenPaths": [item for item in argv if _under_any(item, forbidden)],
        "status": verify.INFRA,
        "failedCriteria": [],
        "reason": None,
        "verdictText": "",
    }
    if launch["timedOut"]:
        outcome["reason"] = "the verifier did not finish inside its wall clock"
        return outcome
    if not launch["started"]:
        outcome["reason"] = launch["error"]
        return outcome
    if not verdict_path.is_file():
        outcome["reason"] = f"the verifier wrote no {verdict_path.name}"
        return outcome
    text = verdict_path.read_text(encoding="utf-8")
    outcome["verdictText"] = text
    try:
        raw = json.loads(text)
    except ValueError as error:
        outcome["reason"] = f"the verdict is not JSON: {error}"
        return outcome
    if not isinstance(raw, dict):
        outcome["reason"] = "the verdict is not a JSON object"
        return outcome
    outcome["status"] = verify.normalize_status(raw.get("status"))
    outcome["failedCriteria"] = [str(item) for item in raw.get("failedCriteria") or []]
    outcome["reason"] = raw.get("reason")
    return outcome


def _mapping(*, chain, system, repeat, out_dir, paths, criteria_path, verdict_path,
             config) -> dict:
    return {
        "python": sys.executable,
        "eval": str(pool.EVAL_ROOT),
        "out": str(out_dir),
        "chain": chain["chainId"],
        "task": chain.get("task") or "",
        "system": system,
        "repeat": repeat,
        "artifact": str(paths["artifact"]),
        "home": str(paths["home"]),
        "work": str(paths["work"]),
        "verdict": str(verdict_path),
        "criteria": str(criteria_path),
        "config": str(_resolve_asset(config)) if config else "",
        "attemptCeiling": chain["attemptCeiling"],
        "wallClockMs": chain["wallClockMs"],
    }


# --------------------------------------------------------------------------- one arm
def _run_arm(*, out_dir, chain, system, repeat, order, system_cfg, verifier_cfg,
             criteria_path, sibling: str) -> dict:
    """One system, one chain, one repeat: isolated, launched, judged, classified."""
    paths = run_paths(out_dir, chain["chainId"], system, repeat)
    sibling_paths = run_paths(out_dir, chain["chainId"], sibling, repeat)
    for key in ("home", "work", "artifact"):
        paths[key].mkdir(parents=True, exist_ok=True)
    (paths["home"] / "tmp").mkdir(parents=True, exist_ok=True)

    verdict_path = paths["run"] / "verdict.json"
    mapping = _mapping(chain=chain, system=system, repeat=repeat, out_dir=out_dir,
                       paths=paths, criteria_path=criteria_path, verdict_path=verdict_path,
                       config=system_cfg.get("config"))
    sibling_roots = [sibling_paths["home"], sibling_paths["work"], sibling_paths["artifact"]]

    # The canary goes into the *other* arm's home before anything is judged, and the sibling
    # digest is taken after it, so the canary itself never looks like contamination.
    canary = _plant_canary(sibling_paths["home"])
    sibling_ran = sibling_paths["artifact"].is_dir()
    digest_before = _evidence_digest(sibling_paths["run"])

    env, stripped = _arm_env(paths["home"], system_cfg.get("env"), mapping,
                             forbidden=sibling_roots)
    launch = _launch(_launch_argv(system_cfg, mapping), cwd=paths["work"], env=env,
                     timeout_seconds=float(chain["wallClockMs"]) / 1000.0,
                     log_path=paths["log"])
    attempts = _count_attempts(paths["artifact"])
    usage = _read_usage(paths["artifact"])

    if launch["started"]:
        judge = _judge(verifier_cfg, mapping=mapping, verdict_path=verdict_path,
                       home=paths["verifierHome"], work=paths["verifierWork"],
                       log_path=paths["verifierLog"], forbidden=sibling_roots)
    else:
        # Nothing ran, so there is nothing to grade. Saying so is not the same as grading an
        # empty directory and recording a task failure for a launch that never happened.
        judge = {"status": verify.INFRA, "argv": [], "exitCode": None, "seconds": 0.0,
                 "timedOut": False, "log": None, "verdictPath": str(verdict_path),
                 "strippedEnv": [], "forbiddenPaths": [], "failedCriteria": [],
                 "reason": launch["error"], "verdictText": ""}
    digest_after = _evidence_digest(sibling_paths["run"])

    status = verify.INFRA if not launch["started"] else judge["status"]
    outcome, failure_class, reason = classify(
        status=status, timed_out=launch["timedOut"], attempts=attempts,
        attempt_ceiling=chain["attemptCeiling"], reason=judge.get("reason"))

    leaked = bool(canary["nonce"]) and canary["nonce"] in (judge.get("verdictText") or "")
    contaminated = sibling_ran and digest_before != digest_after
    roots_disjoint = all(
        not _under_any(str(paths[key]), [sibling_paths[key]])
        for key in ("home", "work", "artifact"))
    if leaked:
        outcome, failure_class = INFRA, "infra"
        reason = ("the verifier read the other arm's home: the canary nonce appears in its "
                  "verdict, so that verdict is not independent")
    elif contaminated:
        outcome, failure_class = INFRA, "infra"
        reason = (f"the other arm's evidence changed while this run was live "
                  f"({sibling} was {digest_before[:19]}..., then {digest_after[:19]}...)")
    elif not roots_disjoint:
        outcome, failure_class = INFRA, "infra"
        reason = "this arm's roots are not disjoint from the other arm's"
    elif judge.get("forbiddenPaths"):
        outcome, failure_class = INFRA, "infra"
        reason = ("the verifier was handed a path belonging to the other arm: "
                  + ", ".join(judge["forbiddenPaths"][:3]))

    return {
        "chainId": chain["chainId"],
        "system": system,
        "repeat": repeat,
        "order": order,
        "outcome": outcome,
        "failureClass": failure_class,
        "reason": reason,
        "verifierStatus": judge["status"],
        "failedCriteria": judge.get("failedCriteria") or [],
        "attempts": attempts,
        "attemptCeiling": chain["attemptCeiling"],
        "wallClockMs": chain["wallClockMs"],
        "timedOut": launch["timedOut"],
        "seconds": launch["seconds"],
        "exitCode": launch["exitCode"],
        "cost": cost_of(chain.get("price"), usage),
        "usage": usage,
        "isolation": {
            "home": str(paths["home"]),
            "work": str(paths["work"]),
            "artifact": str(paths["artifact"]),
            "siblingSystem": sibling,
            "siblingHome": str(sibling_paths["home"]),
            "rootsDisjoint": roots_disjoint,
            "strippedEnv": stripped,
            "verifierForbiddenPaths": judge.get("forbiddenPaths") or [],
            "sibling": {
                "checked": sibling_ran,
                "why": None if sibling_ran else
                       "the other arm had not run yet, so there was no evidence to contaminate",
                "digestBefore": digest_before,
                "digestAfter": digest_after,
                "untouched": (digest_before == digest_after) if sibling_ran else None,
            },
            "canary": {"path": canary["path"], "sha256": canary["sha256"],
                       "inVerdict": leaked},
            # What this platform can and cannot prove, stated instead of implied. There is no
            # seccomp on win32 and no ACL is applied: both arms run as this user. The claims
            # that *are* machine-checkable are the three above.
            "confinement": {"seccomp": "unsupported-on-win32", "acl": "not-applied",
                            "mechanism": "separate-home + path-scope + canary"},
        },
        "verifier": {
            "argv": judge["argv"],
            "exitCode": judge["exitCode"],
            "seconds": judge["seconds"],
            "timedOut": judge["timedOut"],
            "log": judge["log"],
            "verdictPath": judge["verdictPath"],
            "strippedEnv": judge.get("strippedEnv") or [],
        },
        "artifact": str(paths["artifact"]),
        "log": str(paths["log"]),
    }


# --------------------------------------------------------------------------- the run
def _prepare_out(out_dir: Path) -> None:
    """Refuse to write into a directory that already holds a paired result.

    Same rule as `runner.prepare_out`, for the same reason: two runs in one directory is how
    the second run's numbers get attributed to the first run's tasks.
    """
    if (out_dir / "paired-result.json").is_file() or (out_dir / "manifest.json").is_file():
        raise PairedError(
            f"{out_dir} already holds a paired result; pass a new --out. Overwriting is how "
            "one comparison's verdicts get attributed to another comparison's runs")


def _summarize_runs(runs) -> dict:
    """Counts per outcome and per failure class, with `exhausted` never folded into `failed`."""
    outcomes = {outcome: 0 for outcome in OUTCOMES}
    classes = {name: 0 for name in FAILURE_CLASSES}
    for run in runs:
        outcomes[run["outcome"]] = outcomes.get(run["outcome"], 0) + 1
        if run.get("failureClass"):
            classes[run["failureClass"]] = classes.get(run["failureClass"], 0) + 1
    return {
        "runs": len(runs),
        "outcomes": outcomes,
        "failureClasses": classes,
        "passed": outcomes[PASSED],
        "failed": outcomes[FAILED],
        "exhausted": outcomes[EXHAUSTED],
        "unjudged": outcomes[UNJUDGED],
        "infra": outcomes[INFRA],
        "attempts": sum(run.get("attempts") or 0 for run in runs),
        "seconds": round(sum(run.get("seconds") or 0.0 for run in runs), 2),
        "cost": sum_cost([run.get("cost") for run in runs]),
    }


def run_paired(manifest_path, *, out_dir, repeats: int | None = None,
               chain_ids=None, record=None, overrides=None) -> dict:
    """Run every chain twice, interleaved, and write one machine-readable result.

    `chain_ids` selects a subset (a smoke run); `repeats` overrides the manifest. Both are
    recorded, so a result always says what it covered rather than what it inherited.
    `overrides` is how `--profile`/`--grading` on the command line replace the suite's own
    arms and grader; what was used is hashed into `sources`.
    """
    manifest = load_manifest(manifest_path, overrides=overrides)
    pending = placeholders(manifest)
    if pending:
        raise PairedError(
            "placeholder-task: " + ", ".join(pending) + " still read `" + PLACEHOLDER
            + "`. The manifest is an example: fill the task, the criteria, both systems and "
              "the verifier before running a comparison that would measure nothing")
    absent = missing_arms(manifest)
    if absent:
        raise PairedError(
            "arm-not-installed: " + ", ".join(
                f"{item['system']} ({item['path']})" for item in absent)
            + ". The profile declares these arms `installed: false`: installing the system "
              "is an environment fact, not a config field, and a comparison that launched "
              "nothing for one side would produce a difference nobody measured")
    repeats = int(repeats or manifest.get("repeats") or DEFAULT_REPEATS)
    if not 1 <= repeats <= MAX_REPEATS:
        raise PairedError(f"repeats {repeats} is outside 1..{MAX_REPEATS}")
    chains = list(manifest["chains"])
    if chain_ids:
        wanted = list(chain_ids)
        known = {chain["chainId"] for chain in chains}
        unknown = sorted(set(wanted) - known)
        if unknown:
            raise PairedError(f"unknown chain(s) {unknown}; the manifest declares "
                              f"{sorted(known)}")
        chains = [chain for chain in chains if chain["chainId"] in set(wanted)]
        if not chains:
            raise PairedError("no chain was selected, so nothing would be compared")

    out_dir = Path(out_dir)
    _prepare_out(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()

    criteria_paths = {}
    for chain in chains:
        path = out_dir / "chains" / chain["chainId"] / "criteria.json"
        core.write_json(path, {"chainId": chain["chainId"], "task": chain.get("task"),
                               "criteria": chain["criteria"]})
        criteria_paths[chain["chainId"]] = path

    entries = schedule([chain["chainId"] for chain in chains], SYSTEMS, repeats)
    by_chain = {chain["chainId"]: chain for chain in chains}
    systems = manifest["systems"]
    runs = []
    for step in entries:
        system = step["system"]
        sibling = SYSTEMS[1] if system == SYSTEMS[0] else SYSTEMS[0]
        runs.append(_run_arm(
            out_dir=out_dir, chain=by_chain[step["chainId"]], system=system,
            repeat=step["repeat"], order=step["order"], system_cfg=systems[system],
            verifier_cfg=manifest["verifier"],
            criteria_path=criteria_paths[step["chainId"]], sibling=sibling))

    totals = {name: _summarize_runs([run for run in runs if run["system"] == name])
              for name in SYSTEMS}
    planned = len(entries)
    passed = sum(1 for run in runs if run["outcome"] == PASSED)
    result = {
        "pairedId": manifest.get("pairedId"),
        "manifest": str(Path(manifest_path)),
        # The hash, not just the path: a result and the manifest on disk today are only the
        # same experiment if the bytes still match, and this is the cheap way to tell.
        "manifestSha256": core.sha256_file(manifest_path),
        "specVersion": PAIRED_VERSION,
        "title": manifest.get("title"),
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
        "seconds": round(time.time() - started, 2),
        "repeats": repeats,
        "chains": [chain["chainId"] for chain in chains],
        "planned": planned,
        "produced": len(runs),
        "statisticalGate": verify.MIN_JUDGED,
        "note": REPEAT_NOTE.format(repeats=repeats, gate=verify.MIN_JUDGED,
                                   judged=len(runs) // 2),
        "systems": {name: {"label": (systems[name] or {}).get("label"),
                           "config": (systems[name] or {}).get("config"),
                           "installed": (systems[name] or {}).get("installed", True)}
                    for name in SYSTEMS},
        "verifier": {"script": (manifest["verifier"] or {}).get("script"),
                     "command": (manifest["verifier"] or {}).get("command"),
                     "grading": (manifest["verifier"] or {}).get("grading")},
        # The two files the arms and the grader came from, hashed for the same reason the
        # manifest is: a comparison is only this comparison while those bytes still match.
        "sources": {key: {"path": manifest.get(key), "sha256": core.sha256_file(manifest[key])}
                    for key in ("profilePath", "gradingPath") if manifest.get(key)},
        "schedule": entries,
        "runs": runs,
        "totals": totals,
        "identity": bundle.identity(),
    }
    if record:
        result["runRecord"] = dict(record)
    result["exitCode"] = 0 if planned and passed == planned else 1
    core.write_json(out_dir / "paired-result.json", result)
    return result


# --------------------------------------------------------------------------- diagnosis
def _ordered_chains(runs) -> list:
    seen = []
    for run in runs:
        if run["chainId"] not in seen:
            seen.append(run["chainId"])
    return seen


def compare_results(result: dict) -> dict:
    """The gap diagnosis: per chain, per failure class, plus the sentence about repeats.

    This is a **diagnosis**, not a verdict. Nothing here corrects for multiplicity, nothing
    here has a denominator worth testing, and the payload says so in `note` and in
    `statistical`. A reader who wants a statistical claim needs `verify.MIN_JUDGED` judged
    runs per arm, which is a different (and much more expensive) experiment.
    """
    runs = list(result.get("runs") or [])
    systems = list(result.get("systems") or SYSTEMS)
    repeats = int(result.get("repeats") or DEFAULT_REPEATS)
    left, right = systems[0], systems[1]

    rows = []
    for chain_id in _ordered_chains(runs):
        row = {"chainId": chain_id}
        for system in systems:
            row[system] = _summarize_runs(
                [run for run in runs
                 if run["chainId"] == chain_id and run["system"] == system])
        row["gap"] = {
            "outcomes": {key: row[right]["outcomes"][key] - row[left]["outcomes"][key]
                         for key in OUTCOMES},
            "failureClasses": {key: row[right]["failureClasses"][key]
                                      - row[left]["failureClasses"][key]
                               for key in FAILURE_CLASSES},
        }
        rows.append(row)

    totals = {system: _summarize_runs([run for run in runs if run["system"] == system])
              for system in systems}
    judged = {system: totals[system]["passed"] + totals[system]["failed"]
              for system in systems}
    by_class = {
        system: dict(totals[system]["failureClasses"]) for system in systems
    }

    diagnosis = []
    worse = []
    for row in rows:
        gap = row["gap"]["outcomes"]
        worse_here = (gap[FAILED] > 0 or gap[EXHAUSTED] > 0 or gap[INFRA] > 0
                      or gap[UNJUDGED] > 0 or gap[PASSED] < 0)
        if worse_here:
            worse.append(row["chainId"])
        diagnosis.append(
            f"{row['chainId']}: {right} passed {row[right]['passed']}/{row[right]['runs']} "
            f"vs {left} {row[left]['passed']}/{row[left]['runs']} "
            f"(delta {gap[PASSED]:+d}); failed {row[right]['failed']}/{row[left]['failed']}, "
            f"exhausted {row[right]['exhausted']}/{row[left]['exhausted']}, "
            f"infra {row[right]['infra']}/{row[left]['infra']}")
    for system in systems:
        classes = by_class[system]
        diagnosis.append(
            f"{system}: task {classes['task']}, handling {classes['handling']}, "
            f"infra {classes['infra']} failure(s); cost {totals[system]['cost']['status']}")
    if not worse:
        diagnosis.append(f"{right} is not behind {left} on any chain in this diagnostic")
    else:
        diagnosis.append(f"{right} is behind {left} on: " + ", ".join(worse))

    payload = {
        "command": "compare-paired",
        "pairedId": result.get("pairedId"),
        "systems": systems,
        "repeats": repeats,
        "chains": len(rows),
        "totals": totals,
        "byFailureClass": by_class,
        "perChain": rows,
        "diagnosis": diagnosis,
        "worse": worse,
        "statistical": {
            "gate": verify.MIN_JUDGED,
            "judged": judged,
            "meetsGate": all(count >= verify.MIN_JUDGED for count in judged.values()),
            "conclusion": None,
        },
        "note": REPEAT_NOTE.format(repeats=repeats, gate=verify.MIN_JUDGED,
                                   judged=max(judged.values()) if judged else 0),
    }
    payload["exitCode"] = 1 if worse else 0
    return payload


# --------------------------------------------------------------------------- cli
def _resolve_manifest(value) -> Path:
    path = Path(str(value or "eval/suites/dim-paired.json"))
    return path if path.is_absolute() else (pool.REPO_ROOT / path)


def _resolve_out(value) -> Path:
    path = Path(str(value))
    return path if path.is_absolute() else (pool.REPO_ROOT / path)


def cmd_validate(args) -> int:
    path = _resolve_manifest(args.manifest)
    try:
        raw = core.read_json(path)
    except (OSError, ValueError) as error:
        print(json.dumps({"command": "validate-paired", "manifest": str(path), "ok": False,
                          "problems": [str(error)]}, ensure_ascii=False, indent=2))
        return 2
    merged, problems = audit(_apply_overrides(raw, {PROFILE_KEY: getattr(args, "profile", None),
                                                   GRADING_KEY: getattr(args, "grading", None)}))
    pending = placeholders(merged)
    absent = missing_arms(merged)
    payload = {
        "command": "validate-paired",
        "manifest": str(path),
        "profile": merged.get("profilePath"),
        "grading": merged.get("gradingPath"),
        "pairedId": merged.get("pairedId"),
        "chains": len(merged.get("chains") or []),
        "repeats": merged.get("repeats", DEFAULT_REPEATS),
        "placeholders": pending,
        # "No schema problem" is not "it would run": an arm the profile declares
        # `installed: false` is a complete config for a system this machine does not have,
        # and `run` will refuse it by name. Both facts are stated rather than merged into one.
        "notInstalled": [item["system"] for item in absent],
        "runnable": not problems and not pending and not absent,
        "problems": problems,
        "ok": not problems,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


def _print_source(command: str, problems, detail: dict) -> int:
    payload = {"command": command, "ok": not problems, "problems": problems, **detail}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


def cmd_profile(args) -> int:
    """Check the arm profile on its own: are both arms declared, and is each launch usable?"""
    if not args.profile:
        return _print_source("profile-check", ["profile: name the file (`--profile <path>`)"], {})
    path = _resolve_manifest_file(args.profile)
    try:
        document = core.read_json(path)
    except (OSError, ValueError) as error:
        return _print_source("profile-check", [f"profile: {path}: {error}"],
                             {"profilePath": str(path)})
    problems = validate_profile(document)
    arms = {name: {"label": ((document.get("systems") or {}).get(name) or {}).get("label"),
                   "installed": ((document.get("systems") or {}).get(name) or {}).get(
                       "installed", True)}
            for name in SYSTEMS}
    return _print_source("profile-check", problems,
                         {"profilePath": str(path),
                          "profileId": (document or {}).get("profileId"),
                          "systems": arms,
                          "notInstalled": [item["system"] for item in missing_arms(document)]})


def cmd_grading(args) -> int:
    """Check the grader on its own: the contract file, the verifier argv, the default entry."""
    if not args.grading:
        return _print_source(
            "grading-check",
            ["grading: name the directory or its manifest (`--grading <dir|manifest.json>`)"],
            {})
    root, manifest_path = _grading_root(args.grading)
    try:
        document = core.read_json(manifest_path)
    except (OSError, ValueError) as error:
        return _print_source("grading-check", [f"grading: {manifest_path}: {error}"],
                             {"gradingRoot": str(root), "manifest": str(manifest_path)})
    problems = validate_grading(document, root=root)
    return _print_source("grading-check", problems,
                         {"gradingRoot": str(root), "manifest": str(manifest_path),
                          "gradingVersion": (document or {}).get("gradingVersion"),
                          "contract": (document or {}).get("contract"),
                          "default": (document or {}).get("default"),
                          "verifiers": sorted((document or {}).get("verifiers") or {})})


def cmd_run(args) -> int:
    out = _resolve_out(args.out)
    try:
        result = run_paired(_resolve_manifest(args.manifest), out_dir=out,
                            repeats=args.repeats, chain_ids=args.chain,
                            overrides={PROFILE_KEY: getattr(args, "profile", None),
                                       GRADING_KEY: getattr(args, "grading", None)})
    except PairedError as error:
        print(json.dumps({"command": "run-paired", "ok": False, "reason": str(error)} ,
                         ensure_ascii=False, indent=2))
        print(f"eval paired run: {error}", file=sys.stderr)
        return 2
    payload = {
        "command": "run-paired",
        "ok": result["exitCode"] == 0,
        "pairedId": result["pairedId"],
        "planned": result["planned"],
        "repeats": result["repeats"],
        "chains": result["chains"],
        "totals": result["totals"],
        "sources": result.get("sources") or {},
        "note": result["note"],
        "result": str(out / "paired-result.json"),
        "exitCode": result["exitCode"],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return result["exitCode"]


def cmd_compare(args) -> int:
    path = _resolve_out(args.results)
    if path.is_dir():
        path = path / "paired-result.json"
    try:
        result = core.read_json(path)
    except (OSError, ValueError) as error:
        print(json.dumps({"command": "compare-paired", "ok": False,
                          "problems": [f"{path}: {error}"]}, ensure_ascii=False, indent=2))
        print(f"eval paired compare: {path}: {error}", file=sys.stderr)
        return 2
    if not isinstance(result, dict) or "runs" not in result:
        print(json.dumps({"command": "compare-paired", "ok": False,
                          "problems": [f"{path} is not a paired result (no `runs`)"]
                          }, ensure_ascii=False, indent=2))
        return 2
    payload = compare_results(result)
    payload["results"] = str(path)
    if args.out:
        core.write_json(_resolve_out(args.out), payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload["exitCode"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval.paired",
        description="Paired same-task comparison: two systems, one verifier, interleaved")
    sub = parser.add_subparsers(dest="command", required=True)

    validate_cmd = sub.add_parser("validate", help="schema-check a paired manifest")
    validate_cmd.add_argument("--manifest", default="eval/suites/dim-paired.json")
    validate_cmd.add_argument("--profile", default=None,
                              help="use this arm profile instead of the manifest's own "
                                   f"`{PROFILE_KEY}` block")
    validate_cmd.add_argument("--grading", default=None,
                              help="use this grader instead of the manifest's own "
                                   f"`{GRADING_KEY}` block")
    validate_cmd.set_defaults(func=cmd_validate)

    profile_cmd = sub.add_parser(
        "profile", help="schema-check the arm profile (both arms, one launch each)")
    profile_cmd.add_argument("--profile", default="eval/profiles/paired.json")
    profile_cmd.set_defaults(func=cmd_profile)

    grading_cmd = sub.add_parser(
        "grading", help="schema-check the external grader's directory and its contract")
    grading_cmd.add_argument("--grading", default="eval/grading",
                             help="a grading directory or its manifest.json")
    grading_cmd.set_defaults(func=cmd_grading)

    run_cmd = sub.add_parser(
        "run", help="run every chain twice, interleaved, under a per-chain ceiling")
    run_cmd.add_argument("--manifest", default="eval/suites/dim-paired.json")
    run_cmd.add_argument("--profile", default=None,
                         help="use this arm profile instead of the manifest's own")
    run_cmd.add_argument("--grading", default=None,
                         help="use this grader instead of the manifest's own")
    run_cmd.add_argument("--out", required=True)
    run_cmd.add_argument("--repeats", type=int, default=None)
    run_cmd.add_argument("--chain", action="append", default=None,
                         help="compare only this chain (repeatable); a smoke run")
    run_cmd.set_defaults(func=cmd_run)

    compare_cmd = sub.add_parser(
        "compare", help="gap diagnosis over a paired result; not a statistical conclusion")
    compare_cmd.add_argument("--paired", action="store_true",
                             help="accepted because `xtask eval compare --paired` spells it")
    compare_cmd.add_argument("--results", required=True)
    compare_cmd.add_argument("--out", default=None)
    compare_cmd.set_defaults(func=cmd_compare)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
