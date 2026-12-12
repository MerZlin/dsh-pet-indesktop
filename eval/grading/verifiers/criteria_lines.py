#!/usr/bin/env python
"""The example external verifier: one arm, one criteria document, one verdict file.

Deterministic, offline, no model. It exists to make `eval/grading/README.md` executable and
to give both arms of a paired comparison a judge that is a **separate process started after
the system is gone** — not a function the runner calls, and not a summary the system wrote
about itself.

What it does, in order:

1. reads `--criteria` (`{"chainId", "task", "criteria": [<line>, …]}`);
2. reads `<artifact>/answer.txt` — the answer the arm left behind;
3. every criterion line must appear in that answer, case-insensitively and with runs of
   whitespace flattened, or it is listed in `failedCriteria`;
4. writes `{status, failedCriteria, reason}` to `--out`.

Exit code is about this verifier, never about the answer: `0` judged (whatever the verdict),
`3` could not judge (missing argument, unreadable criteria, unwritable verdict path). A
non-zero exit plus a written verdict is still read from the file — the runner keeps both and
believes the file, because an answer the grader could not finish judging is not a pass.

Deliberately missing: any notion of "good enough". A criterion is a line that must be there;
a chain that needs a rubric, a file digest or an exit code changes this script, not the
contract — the three argv facts and three verdict fields stay as they are.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

#: Where an arm leaves the answer this grader reads. One name, documented in the README.
ANSWER_FILE = "answer.txt"

#: The status this grader may write. It does not invent new ones: `eval/verify.py` owns the
#: vocabulary, and `paired.normalize_status` maps anything it does not know to a `fail`.
PASS = "pass"
FAIL = "fail"


def _flatten(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def grade(artifact: Path, criteria_doc: dict) -> dict:
    """The whole judgement, as a pure function of (this arm's artefact, the criteria)."""
    lines = [str(item) for item in (criteria_doc.get("criteria") or [])]
    answer_path = Path(artifact) / ANSWER_FILE
    if not answer_path.is_file():
        return {"status": FAIL, "failedCriteria": lines,
                "reason": f"该臂没有留下 {ANSWER_FILE}，{len(lines)} 条判据一条都没法判"}
    answer = _flatten(answer_path.read_text(encoding="utf-8", errors="replace"))
    failed = [line for line in lines if _flatten(line) not in answer]
    if failed:
        return {"status": FAIL, "failedCriteria": failed,
                "reason": f"答案里缺 {len(failed)}/{len(lines)} 条判据：{failed[0][:120]}"}
    return {"status": PASS, "failedCriteria": [],
            "reason": f"答案逐条对上了 {len(lines)} 条判据"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="grade one arm against its criteria")
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--criteria", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        criteria_doc = json.loads(Path(args.criteria).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"criteria_lines: cannot read {args.criteria}: {error}", file=sys.stderr)
        return 3
    if not isinstance(criteria_doc, dict):
        print(f"criteria_lines: {args.criteria} is not a JSON object", file=sys.stderr)
        return 3
    verdict = grade(Path(args.artifact), criteria_doc)
    try:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(verdict, ensure_ascii=False), encoding="utf-8")
    except OSError as error:
        print(f"criteria_lines: cannot write {args.out}: {error}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
