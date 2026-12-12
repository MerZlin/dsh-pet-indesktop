"""The evidence package one stage gate is allowed to read.

Why this exists
---------------
Stages one to six each need the same eight facts before a promotion can be argued: which
run, against which version of the acceptance spec, over which initial tree, with which
event stream, judged by which independent verifier, ending how, with which resource
samples, and with what the user actually saw. Until this module existed those facts lived
in four places that never met (the Rust integration tests, the product pytest, a manual
live acceptance, prose in a report), so "stage 3 is green" was assembled by hand and the
next reader had no way to re-check it.

One run manifest names those eight facts and pins every file behind them, and
`eval.manifest check` is the mechanical part: a manifest and the evidence it names are
compared, and the answer is a list of what did not hold.

What it refuses
---------------
* **It does not default a missing field.** None of the eight is optional and no absent
  value is filled in from a sibling field, an environment variable or a previous run. A
  field that is not there is reported by name, and a field that is there but empty is a
  different sentence with the same verdict.
* **It does not accept a field it does not understand.** An unknown key is an error:
  `eventCount` beside `events` is a typo that would otherwise read as a fine manifest, and
  a gate that silently ignores a field is a gate whose evidence is partly unexamined.
* **It does not decide identity from one witness.** `runId` is compared with the directory
  the manifest sits in, and every artifact path has to resolve inside that directory, so a
  package copied from another run and edited at the top level is caught by where its
  evidence still lives.
* **It does not take a digest on faith.** Every declared sha256 is recomputed from the
  bytes, and `initialFingerprint` is re-derived with `core`'s one digest implementation, so
  a tree that moved since the run is visible rather than assumed stable.
* **It does not skip what it cannot find.** A declared artifact that is missing, a counted
  stream whose non-blank line count disagrees with the declared count, and an independent
  verification with no output are all failures. "No output" is never "nothing to object".

Two failure classes, two exit codes
-----------------------------------
The authoring rules -- which fields, in what spelling, in which run directory, and which
terminal states a stage gate may promote -- are decided from the manifest's own text and
exit `2`: editing the manifest is the whole fix. The comparison rules -- file present,
digest equal, count equal, verification output non-empty, fingerprint equal -- are decided
from the bytes on disk and exit `1`: the evidence does not back the claim. `0` means both
held and is the only pass.

Layout
------
    runs/<runId>/run-manifest.json   the manifest; any filename works, this is the name
                                     `check` looks for when it is handed the directory
    runs/<runId>/...                 every artifact, named relative to that directory
    <root>/<scope>                   the tree `initialFingerprint.scope` names

    python -m eval.manifest check --manifest runs/<runId> [--root <dir>] [--out <json>]

`--root` is what `initialFingerprint.scope` is relative to and defaults to this repository.
It is a flag rather than a fixed root so that a test can fingerprint a two-file tree
instead of hashing the whole checkout on every run.

The `check` subcommand is the first mechanical piece of the stage gate; a sibling that
*writes* a manifest out of a finished run belongs to the same parser and is the next
batch's job, which is why the command is a subcommand and not a bare flag set.

What is not checked (and must not be read as checked)
-----------------------------------------------------
* That the acceptance spec file's *content* states `acceptance.specVersion`. The version is
  a claim about that file and the file's bytes are pinned; parsing every spec dialect to
  cross-check one string would be a second implementation of each spec model.
* That every entry of `userVisibleEvents` also appears in `events`. Both streams are pinned
  and counted; the subset relation needs an event format this module does not own.
* Anything about the run's quality. `terminalState` and
  `independentVerification.verdict` are read as stated, not inferred; this module decides
  whether the package is complete and consistent, not whether the build is good.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import core, pool, verify

#: The schema this module validates. A manifest that names another version is refused
#: whole rather than checked field by field against rules it may not have been written for.
MANIFEST_VERSION = "run-manifest-1"

#: What `check` looks for when it is handed a run directory instead of a file.
MANIFEST_FILENAME = "run-manifest.json"

#: Every field a manifest must carry, in the order the module docstring lists the facts.
#: Missing is an error, never a default.
REQUIRED = (
    "manifestVersion",
    "stage",
    "runId",
    "acceptance",
    "initialFingerprint",
    "events",
    "independentVerification",
    "resources",
    "userVisibleEvents",
    "terminalState",
)

#: The fields of each object-valued section. A key outside its section's list is unknown.
SECTION_FIELDS = {
    "acceptance": ("specId", "specVersion", "path", "sha256"),
    "initialFingerprint": ("digest", "digestVersion", "scope"),
    "events": ("path", "sha256", "count"),
    "independentVerification": ("path", "sha256", "verdict", "command"),
    "resources": ("path", "sha256", "sampleCount"),
    "userVisibleEvents": ("path", "sha256", "count"),
}

#: Sections whose `path` names a file inside the run directory, in report order.
ARTIFACTS = (
    "acceptance",
    "events",
    "independentVerification",
    "resources",
    "userVisibleEvents",
)

#: The sections that hold one record per line, and the field that declares how many.
COUNTED = {"events": "count", "userVisibleEvents": "count", "resources": "sampleCount"}

#: The product's own turn endings, copied from `contracts/events.schema.json`
#: (`$defs.payloadTurnTerminal.properties.terminalState.enum`). Repeated rather than read
#: from the schema so this module can be opened on its own; `test_manifest.py` pins the two
#: lists to each other so the copy cannot drift.
TERMINAL_STATES = (
    "completed",
    "failed",
    "cancelled",
    "budget_exhausted",
    "delivered_unverified",
)

#: The endings a stage gate may promote. Only `completed` says the turn finished its work:
#: the other four are the product being honest that it did not (failed / cancelled /
#: budget_exhausted) or that nothing verified the answer (delivered_unverified), and a
#: promotion resting on one of those would be a promotion resting on an unfinished run.
ALLOWED_TERMINAL_STATES = ("completed",)

#: The two verdicts an independent verifier may record, borrowed from `verify` so that a
#: manifest and a scoreboard cannot disagree about what the word `pass` means.
VERDICTS = (verify.PASS, verify.FAIL)


# ------------------------------------------------------------------ reading the manifest
def _load(path: Path) -> tuple[Any, list[str]]:
    """`(document, problems)`. An unreadable manifest is a problem, never an empty dict.

    Returning `{}` for a manifest that cannot be read would make the eight missing-field
    problems look like an incomplete manifest instead of an unreadable one, and a caller
    that ignores problems would then be holding something that looks checkable. A file that
    parses to `null` comes back as `None` with *no* problem, so `check` can say "not an
    object" about it rather than pretending it was missing.
    """
    if not path.is_file():
        return None, [f"{path} does not exist"]
    try:
        return core.read_json(path), []
    except OSError as error:
        return None, [f"{path} cannot be read: {error}"]
    except ValueError as error:
        # `UnicodeDecodeError` and `JSONDecodeError` both land here: neither is a verdict
        # about the evidence, only about the file that was supposed to carry it.
        return None, [f"{path} is not UTF-8 JSON: {error}"]


def _text(value: Any) -> str | None:
    """The value as written when it is a non-empty string, else `None`. Never coerces."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def _digest(value: Any) -> str | None:
    """`sha256:<hex>` from either accepted spelling, or `None` when it is not a digest.

    Both spellings are read because `core.normalize_digest` is the one place that decides
    what counts as the same pin, and a manifest written by a lane that spells a bare hex
    should not need editing to be checkable.
    """
    if not isinstance(value, str):
        return None
    normalized = core.normalize_digest(value)
    return normalized if core.PIN_PATTERN.match(normalized) else None


def _section(manifest: Mapping, name: str, problems: list[str]) -> Mapping | None:
    """The named object after its own field list is checked; `None` when it is unusable."""
    value = manifest.get(name)
    if not isinstance(value, Mapping):
        problems.append(
            f"{name}: {type(value).__name__}, not an object; the eight facts are read as "
            "named fields here and nothing guesses which one was meant"
        )
        return None
    for field in SECTION_FIELDS[name]:
        if field not in value:
            problems.append(f"{name}.{field}: missing")
    for field in value:
        if field not in SECTION_FIELDS[name]:
            problems.append(
                f"{name}.{field}: {MANIFEST_VERSION} does not define it, so it would be "
                "recorded and never checked"
            )
    return value


def _present_text(section: Mapping, name: str, field: str, why: str,
                  problems: list[str]) -> str | None:
    """One required string. Absent is reported by `_section`; empty is reported here."""
    value = _text(section.get(field))
    if value is None and field in section:
        problems.append(f"{name}.{field}: present but empty; {why}")
    return value


def _positive_int(section: Mapping, name: str, field: str, problems: list[str]) -> int | None:
    value = section.get(field)
    if field not in section:
        return None
    # `bool` is an `int` in Python, and `"count": true` is not a count.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        problems.append(
            f"{name}.{field}: {value!r} is not a positive whole number; a declared size of "
            "zero would let an empty stream satisfy the field it exists to make countable"
        )
        return None
    return value


def _artifact(section: Mapping, name: str, run_dir: Path,
              problems: list[str]) -> dict | None:
    """`{path, relative, sha256}` for one declared file, or `None` if either fact is unusable."""
    raw = _present_text(section, name, "path", "a fact with no file behind it is a sentence",
                        problems)
    if raw is None:
        return None
    digest = _digest(section.get("sha256"))
    if digest is None:
        if "sha256" in section:
            problems.append(
                f"{name}.sha256: {section['sha256']!r} is not a sha256 digest; a pin that "
                "cannot be recomputed is not a pin"
            )
        return None
    declared = Path(raw)
    if declared.is_absolute():
        problems.append(
            f"{name}.path: {raw} is absolute; artifacts are named relative to "
            f"{run_dir.name}/ so the package stays movable"
        )
        return None
    resolved = (run_dir / declared).resolve()
    # 证据必须落在这个 run 自己的目录里。跨 run 拼证据是最容易发生、也最难事后发现的一类错误，
    # 而"目录归属"可以被机械检查，"作者说这是同一个 run"不能。
    try:
        resolved.relative_to(run_dir.resolve())
    except ValueError:
        problems.append(
            f"{name}.path: {raw} climbs out of {run_dir.name}/; the run directory is the "
            "second witness to runId, and another run's evidence cannot sit in this one"
        )
        return None
    return {"path": resolved, "relative": declared.as_posix(), "sha256": digest}


def _artifact_section(section: Mapping, name: str, run_dir: Path,
                      problems: list[str]) -> dict | None:
    """The artifact plus the fields only its section has (count, verdict, spec version)."""
    entry = _artifact(section, name, run_dir, problems)
    if entry is None:
        return None
    if name == "acceptance":
        spec_version = _present_text(
            section, name, "specVersion",
            "the evidence is graded against a named version of the acceptance spec",
            problems)
        spec_id = _present_text(section, name, "specId",
                                "an unnamed acceptance spec cannot be looked up", problems)
        if spec_version is None or spec_id is None:
            return None
        entry["specId"] = spec_id
        entry["specVersion"] = spec_version
    if name in COUNTED:
        count = _positive_int(section, name, COUNTED[name], problems)
        if count is None:
            return None
        entry[COUNTED[name]] = count
    if name == "independentVerification":
        verdict = section.get("verdict")
        if verdict not in VERDICTS:
            if "verdict" in section:
                problems.append(
                    f"{name}.verdict: {verdict!r} is not one of {list(VERDICTS)}; a verdict "
                    "spelling this build does not know is not a pass"
                )
            return None
        command = section.get("command")
        # `str` is a `Sequence`, and `"verify.py"` is not an argv.
        if (isinstance(command, str) or not isinstance(command, Sequence) or not command
                or not all(_text(part) for part in command)):
            if "command" in section:
                problems.append(
                    f"{name}.command: {command!r} is not a non-empty argv; the command is "
                    "the 'independent' half of the claim, since anyone can write a file "
                    "that says verdict=pass"
                )
            return None
        entry["verdict"] = verdict
        entry["command"] = [str(part) for part in command]
    return entry


def _fingerprint_section(section: Mapping, problems: list[str]) -> dict | None:
    """`{digest, digestVersion, scope}` — a pin plus the tree it is a pin of."""
    digest = _digest(section.get("digest"))
    if "digest" in section and digest is None:
        problems.append(
            f"initialFingerprint.digest: {section['digest']!r} is not a sha256 digest")
    version = _present_text(section, "initialFingerprint", "digestVersion",
                            "a digest whose algorithm is unnamed can only be checked by "
                            "guessing", problems)
    scope = _present_text(section, "initialFingerprint", "scope",
                          "a digest nobody can say the scope of cannot be re-derived",
                          problems)
    if digest is not None and version is not None:
        try:
            # `core.pin_record` is the one place that decides whether a digest spelling and
            # an algorithm name are usable; repeating that table here would be a second
            # implementation that could disagree with the pins everywhere else.
            core.pin_record(digest, version)
        except core.SpecError as error:
            problems.append(f"initialFingerprint: {error}")
            return None
    if scope is not None:
        declared = Path(scope)
        if declared.is_absolute() or ".." in declared.parts:
            problems.append(
                f"initialFingerprint.scope: {scope!r} must be a path relative to --root "
                "that does not climb out of it"
            )
            return None
    if digest is None or version is None or scope is None:
        return None
    return {"digest": digest, "digestVersion": version, "scope": scope}


# ------------------------------------------------------------------------ authoring rules
def _check_version(manifest: Mapping, problems: list[str]) -> None:
    if "manifestVersion" not in manifest:
        return
    version = manifest.get("manifestVersion")
    if version != MANIFEST_VERSION:
        problems.append(
            f"manifestVersion: {version!r} is not {MANIFEST_VERSION!r}; this build checks "
            "one schema and refuses a manifest written for another"
        )


def _check_stage(manifest: Mapping, problems: list[str]) -> str | None:
    """The stage this package is evidence for, as a label.

    Deliberately unconstrained: the stage ids belong to the stage-gate plan, and an enum
    here would reject a correct manifest the day that plan names its stages differently.
    The field is required and must state something; which ids are real is the plan's call.
    """
    if "stage" not in manifest:
        return None
    # 不做枚举：阶段编号的权威在 §9 阶段门计划里，这里另立一张表，计划改名的那天就会把
    # 一份正确的 manifest 判死。字段必须存在且必须说出东西，哪些编号是真的由计划决定。
    stage = _text(manifest.get("stage"))
    if stage is None:
        problems.append(
            f"stage: {manifest['stage']!r} is not a non-empty label; a package that does "
            "not say which gate it is evidence for cannot be filed"
        )
    return stage


def _check_run_id(manifest: Mapping, run_dir: Path, problems: list[str]) -> str | None:
    if "runId" not in manifest:
        return None
    run_id = _text(manifest.get("runId"))
    if run_id is None:
        problems.append(
            f"runId: {manifest['runId']!r} is not a non-empty id; an unnamed run cannot be "
            "matched with the directory that holds its evidence"
        )
        return None
    # 目录名是第二个证人：只有作者自己声明的 runId 时，从别的 run 复制一份再改顶层 id
    # 就能通过，而证据文件其实还留在旧目录里。
    if run_id != run_dir.name:
        problems.append(
            f"runId: {run_id!r} but the manifest sits in {run_dir.name!r}; the directory is "
            "the second witness to the run's identity, so this package is either copied or "
            "mis-filed and both readings mean the evidence is not this run's"
        )
        return None
    return run_id


def _check_terminal_state(manifest: Mapping, problems: list[str]) -> str | None:
    if "terminalState" not in manifest:
        return None
    state = manifest.get("terminalState")
    if state not in TERMINAL_STATES:
        problems.append(
            f"terminalState: {state!r} is not a turn ending this build knows; "
            f"contracts/events.schema.json lists {list(TERMINAL_STATES)}"
        )
        return None
    if state not in ALLOWED_TERMINAL_STATES:
        problems.append(
            f"terminalState: {state!r} is a real ending but not a promotable one; a stage "
            f"gate promotes only {list(ALLOWED_TERMINAL_STATES)}"
        )
        return None
    return state


def validate_shape(manifest: Mapping, run_dir: Path) -> tuple[list[str], dict]:
    """`(problems, plan)`: what the manifest's own text gets wrong, and what to compare.

    Absence is reported once, by the loops below, and every value rule only speaks about a
    field that is present. That is what keeps "missing `events`" and "`events.count` is 0"
    two different sentences: one is a field nobody wrote, the other is a field that says
    nothing, and a reader who is told "missing" for both would go looking for the wrong fix.
    """
    # 每个字段只报一次：缺字段与字段为空是两句不同的话，混成一句会让读者去改错的地方。
    problems: list[str] = []
    for field in REQUIRED:
        if field not in manifest:
            problems.append(
                f"{field}: missing; a stage gate needs it and this module will not supply it")
    for field in manifest:
        if field not in REQUIRED:
            problems.append(
                f"{field}: {MANIFEST_VERSION} does not define it, so nothing would ever "
                "check it (a typo reads as a missing field only by accident)")
    _check_version(manifest, problems)
    plan: dict[str, Any] = {
        "stage": _check_stage(manifest, problems),
        "runId": _check_run_id(manifest, run_dir, problems),
        "terminalState": _check_terminal_state(manifest, problems),
    }
    for name in REQUIRED:
        if name not in SECTION_FIELDS or name not in manifest:
            continue
        section = _section(manifest, name, problems)
        if section is None:
            continue
        if name == "initialFingerprint":
            plan[name] = _fingerprint_section(section, problems)
        else:
            plan[name] = _artifact_section(section, name, run_dir, problems)
    return problems, plan


# ----------------------------------------------------------------------- evidence rules
def reconcile(plan: Mapping, root) -> list[str]:
    """Every way the files on disk fail to back the manifest's claims."""
    problems: list[str] = []
    for name in ARTIFACTS:
        entry = plan.get(name)
        if entry is None:
            continue
        target = entry["path"]
        if not target.is_file():
            problems.append(
                f"{name}.path: {entry['relative']} is not there; the manifest names a file "
                "and a stage gate cannot read a claim it has no bytes for"
            )
            continue
        actual = core.sha256_file(target)
        if actual != entry["sha256"]:
            problems.append(
                f"{name}.path: {entry['relative']} hashes to {actual}, the manifest pins "
                f"{entry['sha256']}; the file the verdict was about is not the file on disk"
            )
            continue
        data = target.read_bytes()
        if name in COUNTED:
            field = COUNTED[name]
            noticed = sum(1 for line in data.splitlines() if line.strip())
            if noticed != entry[field]:
                problems.append(
                    f"{name}.path: {entry['relative']} holds {noticed} non-blank line(s), "
                    f"{field} says {entry[field]}; a truncated stream would otherwise read "
                    "as a short run"
                )
        elif not data.strip():
            problems.append(
                f"{name}.path: {entry['relative']} is empty; an empty {name} output proves "
                "nothing, and 'no output' is not 'nothing to object'"
            )
    verification = plan.get("independentVerification") or {}
    if verification.get("verdict") == verify.FAIL:
        problems.append(
            "independentVerification.verdict: the verifier that ran after the turn recorded "
            f"{verify.FAIL!r}; a stage gate reads only {verify.PASS!r}, and the verifier "
            "being independent is what makes this verdict worth more than the run's own"
        )
    fingerprint = plan.get("initialFingerprint")
    if fingerprint is not None:
        tree = Path(root) / fingerprint["scope"]
        if not tree.is_dir():
            problems.append(
                f"initialFingerprint.scope: {fingerprint['scope']} is not a directory under "
                f"{root}; the tree the run started on is not there to compare"
            )
        else:
            # 复算走 core 的唯一摘要实现；在这里另写一遍"算树指纹"就是第二个裁判，
            # 两边迟早对不上。
            actual = core.tree_digest(tree, fingerprint["digestVersion"])
            if actual != fingerprint["digest"]:
                problems.append(
                    f"initialFingerprint: {fingerprint['scope']} hashes to {actual} "
                    f"({fingerprint['digestVersion']}) now, the manifest pinned "
                    f"{fingerprint['digest']}; the run is bound to the tree it started on"
                )
    return problems


# -------------------------------------------------------------------------------- check
def check(manifest_path, root=None) -> dict:
    """Check one package. Never raises for bad input: every failure is in the report.

    `manifest_path` is the manifest file or the run directory holding it. `root` is what
    `initialFingerprint.scope` is relative to and defaults to this repository.
    """
    path = Path(manifest_path)
    if path.is_dir():
        path = path / MANIFEST_FILENAME
    run_dir = path.parent
    root = pool.REPO_ROOT if root is None else Path(root)
    report: dict[str, Any] = {
        "command": "manifest check",
        "manifestVersion": MANIFEST_VERSION,
        "manifest": str(path),
        "runDir": str(run_dir),
        "root": str(root),
        "runId": None,
        "stage": None,
        "terminalState": None,
        # What the package says it is evidence *for*, so a green report can be filed as a
        # stage record and not just as "the files were there".
        "acceptance": None,
        "verification": None,
        "checked": [],
        "problems": [],
        "evidence": [],
        "ok": False,
        # 2 is the answer for "this is not (yet) a manifest", so a caller that ignores the
        # rest of the report still cannot read an unreadable package as a pass.
        "exitCode": 2,
    }
    document, read_problems = _load(path)
    if read_problems:
        report["problems"] = read_problems
        return report
    if not isinstance(document, Mapping):
        report["problems"] = [(
            f"{path} holds {type(document).__name__}, not an object; {MANIFEST_VERSION} "
            "names fields, and a bare list or string names none of them"
        )]
        return report
    problems, plan = validate_shape(document, run_dir)
    report["runId"] = plan.get("runId")
    report["stage"] = plan.get("stage")
    report["terminalState"] = plan.get("terminalState")
    report["checked"] = [plan[name]["relative"] for name in ARTIFACTS if plan.get(name)]
    acceptance = plan.get("acceptance") or {}
    if acceptance:
        report["acceptance"] = {"specId": acceptance["specId"],
                                "specVersion": acceptance["specVersion"]}
    verification = plan.get("independentVerification") or {}
    if verification:
        report["verification"] = {"verdict": verification["verdict"],
                                  "command": verification["command"]}
    if problems:
        # 不完整的 manifest 不与文件对账：字段清单一次就报全，一次编辑即可回答全部；此时再
        # 掺进"这个文件也不存在"，会让人以为证据红了，其实一个字节都没读。
        # An incomplete manifest is not compared with files: the field list above is
        # complete in one pass, so one edit answers all of it, and mixing in "and also this
        # file does not exist" would suggest the evidence failed when nothing was read.
        report["problems"] = problems
        return report
    evidence = reconcile(plan, root)
    report["evidence"] = evidence
    report["ok"] = not evidence
    report["exitCode"] = 0 if not evidence else 1
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.manifest",
        description=(
            "Reconcile one run manifest with the evidence it names: every declared file "
            "present, every digest recomputed, the run's identity consistent, the terminal "
            "state promotable, and the independent verification non-empty."
        ),
    )
    sub = parser.add_subparsers(required=True)
    check_cmd = sub.add_parser(
        "check", help="both failure classes for one run's evidence package")
    check_cmd.add_argument("--manifest", required=True,
                           help="the run directory, or the manifest file inside it")
    check_cmd.add_argument("--root", default=None,
                           help="the tree initialFingerprint.scope is relative to "
                                "(default: this repository)")
    check_cmd.add_argument("--out", default=None,
                           help="write the report here (JSON); stdout gets it either way")
    args = parser.parse_args(argv)

    report = check(args.manifest, args.root)
    if args.out:
        core.write_json(args.out, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # stdout stays one JSON document for whatever reads the gate; the sentences a person
    # acts on go to stderr, prefixed by which class each belongs to — "edit the manifest"
    # and "the bytes on disk disagree" are two different next actions.
    for line in report["problems"]:
        print(f"  ✗ manifest: {line}", file=sys.stderr)
    for line in report["evidence"]:
        print(f"  ✗ evidence: {line}", file=sys.stderr)
    return report["exitCode"]


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
