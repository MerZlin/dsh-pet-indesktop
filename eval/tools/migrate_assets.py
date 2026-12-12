"""Copy the reproducible H0 assets into `eval/`, and record where each byte came from.

What is migrated
----------------
Code, specs, manifests, verifiers and fixtures — the parts that can be run again. Raw run
output stays where it was: `runs/`, `cells/`, `evidence/`, `evidence-*`, `dryrun/` and
`runs-earlier/` are history, and moving history is how a report loses its receipts.

How paths are handled
---------------------
Specs on disk name absolute evidence paths. A migrated spec that still points into
`evidence/` would grade the archive copy and leave the migrated fixture unused, so the
tool rewrites a path prefix **only when the rewritten target exists inside `eval/`** —
every rewrite is counted and reported, and a path that was not migrated keeps its original
spelling so nothing silently starts pointing at a file that is not there.

Usage
-----
    python eval/tools/migrate_assets.py --check     # report, write nothing
    python eval/tools/migrate_assets.py            # copy + rewrite + provenance
"""
from __future__ import annotations

import argparse
import json
import hashlib
import re
import shutil
import sys
from pathlib import Path

EVAL = Path(__file__).resolve().parent.parent
REPO = EVAL.parent
#: The archive this tool copied out of. This literal is deliberate and stays: the migration
#: ran once, on the machine that held `evidence/45`, and the `REWRITES` prefixes below are
#: the spellings it searched for inside the bytes it copied -- a record of one archive, not a
#: path this checkout can derive. Every other reader derives it (`eval/pool.ARCHIVE_ROOT`, which
#: `spec_factory.E45` forwards, and `repin.EVIDENCE_ROOT`, which takes it from here so the two
#: cannot drift apart).
EVIDENCE = Path("D:/dsh-pet-4.5/evidence/45")

#: lane -> (origin subdir under `evidence/45`, include globs, exclude dir names)
LANES = {
    "h0b": ("h0b", ["*.py", "probes", "fixture", "red", "specs"], []),
    "common": ("h0c/common", ["*.py"], []),
    "fx1": ("h0c/fx1", ["*.py", "prep", "specs", "scenario-specs", "t01", "t02", "t03",
                        "cost.json"], []),
    "fx2": ("h0c/fx2", ["*.py", "t04", "t05", "t06"], []),
    "fx3": ("h0c/fx3", ["*.py", "lib", "fixturegen", "specs", "verify", "fixtures", "probes",
                        "plan.json"], []),
    "fx4": ("h0c/fx4", ["*.py", "runners", "verifiers", "specs", "schema", "fixtures",
                        "bundles"], []),
}

#: Never copied at a lane's top level: these are where a lane writes run output, and run
#: output is history that stays in `evidence/45`.
#:
#: The test is on the *first* path component only. Matching the name anywhere excluded
#: `fixtures/T10-01/workspace/out/.keep` — a fixture file whose name merely collides with
#: a lane's output directory — and the missing marker then made an honest directory pin
#: look like drift.
EXCLUDE_DIRS = {"runs", "cells", "runs-earlier", "evidence", "dryrun", "out", ".tmp",
                ".superseded"}

#: Directory names that are *not* run output when they appear below one of these: `out/`
#: inside a bundle is a fixture's artifact directory, `runs/` inside a fixture is data.
PAYLOAD_DIRS = {"fixtures", "fixture", "seeds", "pristine", "live", "task", "reference",
                "bundles", "expected"}

#: Files that are payload whatever directory they sit in. A task text is what the model
#: reads; rewriting it would change the sample.
PAYLOAD_FILES = {"TASK.md"}

#: Never copied, wherever they appear.
EXCLUDE_ANYWHERE = {"__pycache__"}
EXCLUDE_GLOBS = ("*.pyc", "*.pyo")

#: Files whose text gets a path rewrite pass.
TEXT_SUFFIXES = (".py", ".json", ".md", ".txt", ".toml", ".jsonl", ".yml", ".yaml")

#: Prefix rewrites, applied only when the rewritten target exists under `eval/`.
REWRITES = [
    ("D:/dsh-pet-4.5/evidence/45/h0c/", "lanes/"),
    ("D:\\dsh-pet-4.5\\evidence\\45\\h0c\\", "lanes/"),
    ("D:/dsh-pet-4.5/evidence/45/h0b/", "lanes/h0b/"),
    ("D:\\dsh-pet-4.5\\evidence\\45\\h0b\\", "lanes/h0b/"),
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wanted(relative: Path, includes) -> bool:
    parts = relative.parts
    if any(part in EXCLUDE_ANYWHERE for part in parts):
        return False
    directories = parts[:-1]
    if not any(part in PAYLOAD_DIRS for part in directories):
        if any(part in EXCLUDE_DIRS for part in directories):
            return False
    if any(relative.match(pattern) for pattern in EXCLUDE_GLOBS):
        return False
    if not includes:
        return True
    head = relative.parts[0]
    for pattern in includes:
        if "/" in pattern:
            if str(relative).startswith(pattern):
                return True
        elif Path(pattern).suffix:
            if relative.match(pattern) and len(parts) == 1:
                return True
        elif head == pattern:
            return True
    return False


def is_payload(relative: Path) -> bool:
    """True when the bytes of this file are the sample, not metadata about it.

    A fixture records hashes of its own files (`controls.json` pins the sha256 of the
    artifact a verifier must find untouched). Rewriting a path inside a payload therefore
    invalidates a hash recorded next to it, and the sample fails for a reason that has
    nothing to do with the product. Payloads are copied byte for byte; only the metadata
    that *points at* them is rewritten.
    """
    if relative.name in PAYLOAD_FILES:
        return True
    return any(part in PAYLOAD_DIRS for part in relative.parts[:-1])


def plan_lane(name: str) -> list:
    origin_rel, includes, _ = LANES[name]
    origin = EVIDENCE / origin_rel
    if not origin.is_dir():
        raise SystemExit(f"{name}: origin {origin} is not a directory")
    out = []
    for path in sorted(origin.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(origin)
        if not wanted(relative, includes):
            continue
        out.append((path, relative))
    return out


#: Every path that *will* exist under `eval/` once the copy finishes, POSIX-relative.
#: A rewrite consults this instead of the filesystem so that a file sorted before its own
#: target is still rewritten: `t03/expected/…` comes before `t03/pristine/…`.
MIGRATED: set = set()


#: Directories implied by `MIGRATED`. A manifest names a fixture *directory*, so the
#: membership test has to accept an ancestor of copied files, not only the file itself.
MIGRATED_DIRS: set = set()


def _landed(eval_root: Path, replacement: str, relative: str) -> bool:
    key = replacement + relative
    if key in MIGRATED or key in MIGRATED_DIRS:
        return True
    return (eval_root / replacement / relative).exists()


def _rewrite_string(value: str, eval_root: Path) -> tuple:
    """Point one absolute evidence path at its migrated copy, if that copy exists."""
    for prefix, replacement in REWRITES:
        if not value.startswith(prefix):
            continue
        tail = value[len(prefix):]
        if not _landed(eval_root, replacement, tail):
            return value, 0
        separator = "\\" if "\\" in prefix else "/"
        head = str(eval_root).replace("\\", separator)
        return head + separator + replacement.replace("/", separator) + tail, 1
    return value, 0


def _variants() -> list:
    """Each rewrite prefix in the three spellings a file on disk can use.

    `posix`  `D:/a/b/`              JSON and Python both accept it
    `single` `D:\\a\\b\\`            Python source literals
    `double` `D:\\\\a\\\\b\\\\`          JSON text, where every separator is escaped once
    """
    out = []
    for prefix, replacement in REWRITES:
        if "\\" in prefix:
            out.append((prefix, replacement, "single"))
            out.append((prefix.replace("\\", "\\\\"), replacement, "double"))
        else:
            out.append((prefix, replacement, "posix"))
    return out


def _render(root: Path, replacement: str, style: str) -> str:
    if style == "posix":
        return str(root).replace("\\", "/") + "/" + replacement
    if style == "single":
        return str(root) + "\\" + replacement.replace("/", "\\")
    return str(root).replace("\\", "\\\\") + "\\\\" + replacement.replace("/", "\\\\")


def _unrender(tail: str, style: str) -> str:
    if style == "posix":
        return tail
    if style == "single":
        return tail.replace("\\", "/")
    return tail.replace("\\\\", "/")


def rewrite_textual(text: str, eval_root: Path) -> tuple:
    """Textual rewrite that survives both Python literals and JSON escaping."""
    count = 0
    for prefix, replacement, style in _variants():
        if prefix not in text:
            continue
        pattern = re.compile(re.escape(prefix) + r'([^"]*)')
        rebuilt = []
        cursor = 0
        for match in pattern.finditer(text):
            tail = match.group(1)
            relative = _unrender(tail, style)
            if not relative or not _landed(eval_root, replacement, relative):
                continue
            rebuilt.append(text[cursor:match.start()])
            rebuilt.append(_render(eval_root, replacement, style) + tail)
            cursor = match.end()
            count += 1
        rebuilt.append(text[cursor:])
        text = "".join(rebuilt)
    return text, count


def rewrite_json(text: str, eval_root: Path) -> tuple:
    """Structurally rewrite a JSON file, and refuse to touch it if that would reformat.

    The lanes write JSON with `dumps(ensure_ascii=False, indent=2) + "\\n"`; when the file
    round-trips byte-identically under that spelling, the rewrite changes only the strings
    it was meant to change. When it does not round-trip (a hand-formatted manifest, a data
    file that is not a spec), a *textual* pass does the same rewrite without reformatting
    anything — a migration that silently reformats a pinned input is a re-pin nobody
    reviewed.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return (*rewrite_textual(text, eval_root), "unparseable")
    if json.dumps(payload, ensure_ascii=False, indent=2) + "\n" != text:
        rewritten, hits = rewrite_textual(text, eval_root)
        return rewritten, hits, "textual"
    count = 0

    def walk(node):
        nonlocal count
        if isinstance(node, dict):
            # A key can be a path too: `oracle.fingerprints` is keyed by the file it pins.
            # Rewriting only the values leaves the spec checking the archive path against a
            # digest taken from the migrated one, and every such cell reports `stale`.
            rebuilt = {}
            for key, item in node.items():
                new_key, hits = _rewrite_string(key, eval_root)
                count += hits
                rebuilt[new_key] = walk(item)
            return rebuilt
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, str):
            new, hits = _rewrite_string(node, eval_root)
            count += hits
            return new
        return node

    rewritten = walk(payload)
    if not count:
        return text, 0, "clean"
    return json.dumps(rewritten, ensure_ascii=False, indent=2) + "\n", count, "rewritten"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report only, write nothing")
    parser.add_argument("--only", help="one lane name")
    args = parser.parse_args()

    # The rewrite target set is computed before any byte is written: a spec sorted ahead of
    # its own fixture must still be rewritten, or the migrated asset points at the archive.
    for lane in LANES:
        for _source, relative in plan_lane(lane):
            MIGRATED.add(f"lanes/{lane}/{relative.as_posix()}")
            for parent in relative.parents:
                if str(parent) != ".":
                    MIGRATED_DIRS.add(f"lanes/{lane}/{parent.as_posix()}")

    provenances = {}
    total_files = 0
    total_bytes = 0
    for name in (LANES if not args.only else [args.only]):
        origin_rel = LANES[name][0]
        dest_root = EVAL / "lanes"
        files = plan_lane(name)
        # Empty directories carry meaning here: the FX4 verifier's `S0-bundle-complete`
        # requires a bundle's `run/workspace`, and a workspace that is empty is exactly
        # the state some samples are about. A file-only walk loses them.
        if not args.check:
            origin_root = EVIDENCE / origin_rel
            for folder in sorted(origin_root.rglob("*")):
                if not folder.is_dir():
                    continue
                relative = folder.relative_to(origin_root)
                if wanted(relative, LANES[name][1]):
                    (dest_root / name / relative).mkdir(parents=True, exist_ok=True)
        entries = []
        rewrites = 0
        skipped = []
        for source, relative in files:
            target = dest_root / name / relative
            text_rewritten = 0
            if not args.check:
                target.parent.mkdir(parents=True, exist_ok=True)
                # A directory that only ever holds nothing is still part of a fixture: the
                # FX4 verifier refuses a bundle whose `run/workspace` is missing, and an
                # empty `workspace` is exactly the state that sample is about.
                for parent in relative.parents:
                    if str(parent) != ".":
                        (dest_root / name / parent).mkdir(parents=True, exist_ok=True)
                if source.suffix.lower() in TEXT_SUFFIXES and not is_payload(relative):
                    try:
                        text = source.read_text(encoding="utf-8")
                    except UnicodeDecodeError:
                        shutil.copy2(source, target)
                    else:
                        if source.suffix.lower() == ".json":
                            new_text, text_rewritten, state = rewrite_json(text, EVAL)
                            if state in ("would-reformat", "unparseable"):
                                skipped.append(f"{relative.as_posix()}:{state}")
                        else:
                            new_text, text_rewritten = rewrite_textual(text, EVAL)
                        target.write_text(new_text, encoding="utf-8")
                        rewrites += text_rewritten
                else:
                    shutil.copy2(source, target)
            entries.append({
                "origin": str(source).replace(str(EVIDENCE), "evidence/45"),
                "migrated": f"eval/lanes/{name}/{relative.as_posix()}",
                "sha256": sha256(source),
                "pathRewrites": text_rewritten,
            })
            total_files += 1
            total_bytes += source.stat().st_size
        provenances[name] = {
            "origin": f"evidence/45/{origin_rel}",
            "includes": LANES[name][1],
            "excludedDirs": sorted(EXCLUDE_DIRS),
            "files": entries,
            "pathRewrites": rewrites,
            "notRewritten": skipped[:50],
        }
        print(f"{name:7s} files={len(files):5d} rewrites={rewrites:4d} "
              f"left-alone={len(skipped):3d} -> eval/lanes/{name}")

    print(f"total files={total_files} bytes={total_bytes}")
    if args.check:
        print("check only: nothing written")
        return 0

    payload = {
        "generatedBy": "eval/tools/migrate_assets.py",
        "note": (
            "Raw run output (runs/, cells/, evidence/, dryrun/, runs-earlier/) is NOT "
            "migrated: it is history and stays in evidence/45 untouched. Baselines for "
            "`eval compare` are read from evidence/ read-only, by path, never copied."
        ),
        "evidenceRoot": str(EVIDENCE),
        "evalRoot": str(EVAL),
        "lanes": provenances,
    }
    out = EVAL / "PROVENANCE.json"

    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
