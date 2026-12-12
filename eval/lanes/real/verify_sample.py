"""The verifier for the `eval run` samples: does the tree hold what the task asked for?

Run as its own process, after the harness is gone — never inside it. That ordering is the
whole point: a turn's own summary is the product's claim, and a claim that grades itself
is not a verdict.

    python verify_sample.py --manifest expected/answer.json --workspace <dir> \
        --baseline <dir> --report <file>

The manifest is a list, not a rule in code:

    required[{path, sha256}]   must exist under the workspace with exactly these bytes
    mustRemain[{path, sha256}] must still hold these bytes (the task forbade touching them)
    mustBeAbsent[str]          must not exist (a file the turn was not asked to write)

Exit 0 only when every entry held. Exit 2 is used for "this verifier could not run" — a
missing workspace, an unreadable manifest — which is an infrastructure fact and must not
be mistaken for a sample that failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def check(manifest: dict, workspace: Path) -> tuple:
    checks = {}
    for entry in manifest.get("required") or []:
        target = workspace / entry["path"]
        if not target.is_file():
            checks[entry["path"]] = {"kind": "required", "ok": False, "why": "absent",
                                     "expected": entry["sha256"], "actual": None}
            continue
        actual = sha256_of(target)
        checks[entry["path"]] = {"kind": "required", "ok": actual == entry["sha256"],
                                 "why": "matches" if actual == entry["sha256"]
                                        else "content differs",
                                 "expected": entry["sha256"], "actual": actual}
    for entry in manifest.get("mustRemain") or []:
        target = workspace / entry["path"]
        actual = sha256_of(target) if target.is_file() else None
        checks[entry["path"]] = {"kind": "mustRemain", "ok": actual == entry["sha256"],
                                 "why": "unchanged" if actual == entry["sha256"]
                                        else "the task forbade touching it",
                                 "expected": entry["sha256"], "actual": actual}
    for name in manifest.get("mustBeAbsent") or []:
        target = workspace / name
        checks[name] = {"kind": "mustBeAbsent", "ok": not target.exists(),
                        "why": "absent" if not target.exists() else "the turn wrote a file "
                                                                 "it was not asked for",
                        "expected": None, "actual": None}
    return checks, [name for name, row in checks.items() if not row["ok"]]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="verify one eval run sample")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)

    report_path = Path(args.report) if args.report else None
    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return _finish(report_path, {"verdict": "infra", "why": f"{args.manifest}: {error}",
                                     "checks": {}, "failed": []}, 2)
    workspace = Path(args.workspace)
    if not workspace.is_dir():
        return _finish(report_path, {"verdict": "infra", "why": f"{workspace} is not a "
                                     "directory, so nothing was graded",
                                     "checks": {}, "failed": []}, 2)
    if not (manifest.get("required") or manifest.get("mustRemain")
            or manifest.get("mustBeAbsent")):
        # An empty manifest is a verifier that would pass anything. It is not a pass.
        return _finish(report_path, {"verdict": "infra", "why": "the manifest checks "
                                     "nothing, so a green here would mean nothing",
                                     "checks": {}, "failed": []}, 2)
    checks, failed = check(manifest, workspace)
    payload = {"verdict": "pass" if not failed else "fail",
               "sample": manifest.get("sample"),
               "manifest": str(Path(args.manifest)),
               "workspace": str(workspace),
               "checks": checks, "failed": failed,
               "note": "the verifier ran as its own process, after the harness exited"}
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
