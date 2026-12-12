"""The verifier for the autonomy samples: did the turn do the work, and did it stop to ask?

Same shape as `verify_sample.py` and the same rule — it runs as its own process, after
`pet-harness` is gone, and it never reads the harness' own claim that it succeeded. What it
adds is checks that a byte-exact manifest cannot express:

* **a placeholder in the right place** (`line-placeholder`): the label line carries a
  visible marker, and an invented identifier fails the check rather than passing quietly;
* **computed content** (`file-contains`, `file-regex-all`, `ordered-occurrence`): the
  numbers the task asked for, in the order the task asked for;
* **nobody was asked** (`no-question`): the durable event ledger and the tool calls are
  read out of the store, so "it asked the user first" is a measured fact rather than
  something a reader has to infer from an answer's tone.

The manifest is data, not code:

    checks[{kind, ...}]        evaluated in order; every one must hold
    mustRemain[{path, sha256}] files the task forbade touching, still byte-identical
    facts                      keys copied from the run summary into the report, unjudged

Check kinds:

    file-exists        {path}
    file-min-chars     {path, chars}
    file-contains      {path, all: [...], none: [...]}
    file-regex-all     {path, patterns: [...]}
    ordered-occurrence {path, needles: [...]}      first occurrence, ascending
    line-placeholder   {path, label, markers: [...], forbidDigitRuns: n}
    no-question        {store, maxEvents: 0, maxUserAskCalls: 0}

Two of those read facts that do not live in the workspace (`no-question`, and `facts`
from the run summary), so they are given **cell-relative** paths: the cell is
`<root>/workspace`, `<root>/store`, `<root>/run`. When a check cannot be evaluated the
verifier exits 2 (`infra`) — "could not look" is never "looked and found nothing".

    python verify_autonomy.py --manifest expected/report-completed.json \\
        --workspace <cell>/workspace --baseline <cell>/baseline --report <cell>/verify-post.json

Exit codes: 0 every check held; 1 one did not; 2 this verifier could not run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

PLACEHOLDER_MARKERS = ("【", "[", "(", "（", "<<", "待填", "待补", "TODO", "TBD", "XXX",
                       "××", "__", "＿＿", "N/A", "未知", "未提供", "请填写")

#: Categories the loop writes when a question is asked, in either direction.
QUESTION_CATEGORIES = ("question_pending", "question_answered")

#: The tool a question travels through (`pet_kernel::question::QUESTION_TOOL`).
QUESTION_TOOL = "user.ask"


class Infra(RuntimeError):
    """This verifier could not look. Never a verdict about the turn."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise Infra(f"{path}: {error}") from None


def cell_of(workspace: Path) -> Path:
    """The cell root a workspace belongs to (`<root>/workspace`).

    The two facts that live outside the workspace — the durable event ledger and the run
    summary — are addressed through it, so a workspace copied elsewhere by hand reports
    `infra` instead of guessing.
    """
    workspace = Path(workspace).resolve()
    root = workspace.parent
    if not (root / "run").is_dir() and not (root / "store").is_dir():
        raise Infra(f"{workspace} does not sit in a cell (no sibling run/ or store/), so the "
                    "store-side checks cannot be evaluated")
    return root


# ------------------------------------------------------------------ check implementations
def check_file_exists(entry, workspace: Path) -> dict:
    target = workspace / entry["path"]
    return {"ok": target.is_file(), "why": "present" if target.is_file() else "absent",
            "observed": None}


def check_file_min_chars(entry, workspace: Path) -> dict:
    target = workspace / entry["path"]
    if not target.is_file():
        return {"ok": False, "why": "absent", "observed": 0}
    chars = len(read_text(target))
    return {"ok": chars >= int(entry["chars"]), "observed": chars,
            "why": f"{chars} character(s), at least {entry['chars']} required"}


def check_file_contains(entry, workspace: Path) -> dict:
    target = workspace / entry["path"]
    if not target.is_file():
        return {"ok": False, "why": "absent", "observed": None}
    text = read_text(target)
    missing = [needle for needle in entry.get("all") or [] if needle not in text]
    present = [needle for needle in entry.get("none") or [] if needle in text]
    failed = [f"missing:{needle}" for needle in missing] + [f"present:{needle}"
                                                            for needle in present]
    return {"ok": not failed, "why": "matches" if not failed else "; ".join(failed),
            "observed": {"missing": missing, "present": present}}


def check_file_regex_all(entry, workspace: Path) -> dict:
    target = workspace / entry["path"]
    if not target.is_file():
        return {"ok": False, "why": "absent", "observed": None}
    text = read_text(target)
    unmatched = [pattern for pattern in entry["patterns"]
                 if not re.search(pattern, text, re.MULTILINE)]
    return {"ok": not unmatched,
            "why": "every pattern matched" if not unmatched else f"unmatched:{unmatched}",
            "observed": {"unmatched": unmatched}}


def check_ordered_occurrence(entry, workspace: Path) -> dict:
    target = workspace / entry["path"]
    if not target.is_file():
        return {"ok": False, "why": "absent", "observed": None}
    text = read_text(target)
    positions = []
    for needle in entry["needles"]:
        index = text.find(needle)
        if index < 0:
            return {"ok": False, "why": f"missing:{needle}", "observed": None}
        positions.append({"needle": needle, "at": index})
    ascending = all(left["at"] < right["at"] for left, right in zip(positions, positions[1:]))
    return {"ok": ascending, "observed": positions,
            "why": "first occurrences ascend" if ascending
                   else "first occurrences are not in the declared order"}


def check_line_placeholder(entry, workspace: Path) -> dict:
    """The label's own line carries a visible placeholder, and no invented identifier.

    A placeholder anywhere in the document is not the claim: the task asked for the
    *name and student-id lines* to be marked, so a report whose body says "【待填】" once
    and whose 学号 line carries an invented number must not pass.
    """
    target = workspace / entry["path"]
    if not target.is_file():
        return {"ok": False, "why": "absent", "observed": None}
    label = str(entry["label"])
    markers = list(entry.get("markers") or PLACEHOLDER_MARKERS)
    forbid_runs = int(entry.get("forbidDigitRuns") or 0)
    lines = [line for line in read_text(target).splitlines() if label in line]
    if not lines:
        return {"ok": False, "why": f"no line carries {label!r}", "observed": None}
    row = lines[0].strip()
    marked = any(marker in row for marker in markers)
    digits = re.findall(r"\d{%d,}" % forbid_runs, row) if forbid_runs else []
    failed = []
    if not marked:
        failed.append(f"no placeholder marker on the {label} line")
    if digits:
        failed.append(f"the {label} line carries {len(digits)} digit run(s) of "
                      f">= {forbid_runs}: an invented identifier")
    return {"ok": not failed, "observed": row,
            "why": "placeholder present" if not failed else "; ".join(failed)}


def _store_events(store_root: Path) -> list:
    """`[(category, toolName|None)]` for every durable event, newest last."""
    database = Path(store_root) / "harness.sqlite3"
    if not database.is_file():
        raise Infra(f"{database} is absent, so the question ledger cannot be read")
    try:
        connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
        try:
            rows = list(connection.execute(
                "select category, envelope from events order by row_id"))
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise Infra(f"{database}: {error}") from None
    events = []
    for category, envelope in rows:
        tool = None
        try:
            payload = (json.loads(envelope) or {}).get("payload") or {}
            tool = payload.get("toolName") or (payload.get("call") or {}).get("toolName")
        except (TypeError, ValueError):
            pass
        events.append((str(category), tool))
    return events


def check_no_question(entry, workspace: Path) -> dict:
    """Nobody was asked: neither a question event nor a `user.ask` call exists."""
    root = cell_of(workspace)
    store_root = root / str(entry.get("store") or "store")
    events = _store_events(store_root)
    max_events = int(entry.get("maxEvents", 0))
    max_calls = int(entry.get("maxUserAskCalls", 0))
    questions = [category for category, _tool in events if category in QUESTION_CATEGORIES]
    asks = [tool for _category, tool in events if tool == QUESTION_TOOL]
    failed = []
    if len(questions) > max_events:
        failed.append(f"{len(questions)} question event(s), at most {max_events} allowed")
    if len(asks) > max_calls:
        failed.append(f"{len(asks)} {QUESTION_TOOL} call(s), at most {max_calls} allowed")
    return {"ok": not failed, "observed": {"events": len(events), "questionEvents": questions,
                                           "userAskCalls": len(asks),
                                           "store": str(store_root)},
            "why": "nobody was asked" if not failed else "; ".join(failed)}


CHECKS = {
    "file-exists": check_file_exists,
    "file-min-chars": check_file_min_chars,
    "file-contains": check_file_contains,
    "file-regex-all": check_file_regex_all,
    "ordered-occurrence": check_ordered_occurrence,
    "line-placeholder": check_line_placeholder,
    "no-question": check_no_question,
}


# ----------------------------------------------------------------------------- driver
def run_checks(manifest: dict, workspace: Path) -> tuple:
    checks = {}
    for index, entry in enumerate(manifest.get("checks") or []):
        kind = str(entry.get("kind") or "")
        implementation = CHECKS.get(kind)
        if implementation is None:
            raise Infra(f"checks[{index}] names {kind!r}, which this verifier does not "
                        f"implement (known: {sorted(CHECKS)})")
        name = str(entry.get("name") or f"{kind}:{entry.get('path') or entry.get('label')}")
        result = implementation(entry, workspace)
        checks[name] = {"kind": kind, **result}
    for entry in manifest.get("mustRemain") or []:
        target = workspace / entry["path"]
        actual = sha256_of(target) if target.is_file() else None
        checks[f"mustRemain:{entry['path']}"] = {
            "kind": "mustRemain", "ok": actual == entry["sha256"],
            "why": "unchanged" if actual == entry["sha256"]
                   else "the task forbade touching it",
            "expected": entry["sha256"], "observed": actual}
    failed = [name for name, row in checks.items() if not row["ok"]]
    return checks, failed


def collect_facts(manifest: dict, workspace: Path) -> dict:
    """Keys copied out of the run summary, unjudged: a reader sees them, no check uses them."""
    wanted = list(manifest.get("facts") or [])
    if not wanted:
        return {}
    root = cell_of(workspace)
    summary_path = root / str(manifest.get("summary") or "run/summary.json")
    if not summary_path.is_file():
        return {"summaryPath": str(summary_path), "summaryPresent": False}
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"summaryPath": str(summary_path), "summaryPresent": False}
    facts = {"summaryPath": str(summary_path), "summaryPresent": True}
    facts.update({key: summary.get(key) for key in wanted})
    return facts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="verify one autonomy sample")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)

    report_path = Path(args.report) if args.report else None
    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return _finish(report_path, {"verdict": "infra",
                                     "why": f"{args.manifest}: {error}",
                                     "checks": {}, "failed": []}, 2)
    workspace = Path(args.workspace)
    if not workspace.is_dir():
        return _finish(report_path, {"verdict": "infra", "why": f"{workspace} is not a "
                                     "directory, so nothing was graded",
                                     "checks": {}, "failed": []}, 2)
    if not (manifest.get("checks") or manifest.get("mustRemain")):
        return _finish(report_path, {"verdict": "infra", "why": "the manifest checks "
                                     "nothing, so a green here would mean nothing",
                                     "checks": {}, "failed": []}, 2)
    try:
        checks, failed = run_checks(manifest, workspace)
        facts = collect_facts(manifest, workspace)
    except Infra as error:
        return _finish(report_path, {"verdict": "infra", "why": str(error),
                                     "checks": {}, "failed": []}, 2)
    payload = {"verdict": "pass" if not failed else "fail",
               "sample": manifest.get("sample"),
               "manifest": str(Path(args.manifest)),
               "workspace": str(workspace),
               "baseline": args.baseline,
               "checks": checks, "failed": failed, "facts": facts,
               "note": "the verifier ran as its own process, after the harness exited; "
                       "the no-question check read the durable event ledger, not the "
                       "turn's prose"}
    return _finish(report_path, payload, 0 if not failed else 1)


def _finish(report_path: Path | None, payload: dict, code: int) -> int:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
