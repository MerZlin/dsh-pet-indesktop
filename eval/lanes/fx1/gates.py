"""Which exit codes mean a verifier judged, and whether the artifact it left is this run's.

Two questions decide whether a counterfactual row is evidence:

* **did the verifier reach a verdict?** `verify_t01/t02/t03.py` document their codes as
  `0 pass, 1 fail, 2 usage error, 3 environment error`. Only 0 and 1 are verdicts. A `2`
  means the verifier refused its arguments, a `3` means the toolchain it needs is not
  installed, a negative code or a Windows crash status (`0xC0000005`, `0xFFFFFFF5`) means
  the process died, and `None` means it was never spawned or it timed out. Reading any of
  those as "the verifier rejected this counterfactual" is how a matrix manufactures
  evidence from its own breakage.
* **is the artifact this run's?** A report whose `(mtime, sha256)` is unchanged was not
  written by the invocation being graded; grading it means grading an earlier run.

Both gates report `None` when the row may be graded and a sentence when it may not. A
caller turns the sentence into `infraInvalid` and lists it apart from pass and fail.

The same three gates live in `eval/lanes/fx3/selftest.py` (`GRADED`/`REFUSED`,
`_cell_identity`, `_infra_reason`, fixed in `H0-W47`). They were written twice rather than
imported across lanes because a lane that imports another lane's runner takes on its
failure modes: `fx3/selftest.py` resolves `eval.verify` from the repo root and runs
`run_sample.py`, neither of which FX1 has. The *behaviour* is duplicated on purpose; the
duplication is named in `H0-W51` so that a later change to one is a change to both.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

#: The codes a verifier earns by judging the tree it was given. Everything else is the
#: apparatus, not the answer.
GRADED = (0, 1)

#: What the verifiers' docstrings say the other documented codes mean, so the message a
#: reader gets names the breakage instead of only the number.
CODE_MEANINGS = {
    2: "usage error: the verifier refused its arguments",
    3: "environment error: the toolchain it needs is missing",
}


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tail(text: str, lines: int) -> str:
    kept = [line for line in (text or "").strip().splitlines() if line.strip()]
    return " | ".join(kept[-lines:])[:400]


def artifact_identity(path) -> dict:
    """What an artifact looks like: enough to tell this run's write from an earlier one."""
    path = Path(path)
    if not path.is_file():
        return {"exists": False, "mtimeNs": None, "sha256": None}
    stat = path.stat()
    return {"exists": True, "mtimeNs": stat.st_mtime_ns, "sha256": sha256_file(path)}


def verdict_infra_reason(result: dict) -> str | None:
    """Why this run graded nothing, or `None` when its exit code is a verdict."""
    code = result.get("exitCode")
    if code is None:
        why = "timed out" if result.get("timedOut") else (
            result.get("spawnError") or "produced no exit code")
        detail = tail(result.get("stderr") or "", 2)
        return (f"the verifier never ran to a verdict: it {why}"
                + (f": {detail}" if detail else ""))
    if code in GRADED:
        return None
    meaning = CODE_MEANINGS.get(code)
    detail = tail(result.get("stderr") or "", 2)
    named = f"exit {code} ({meaning})" if meaning else f"exit {code}"
    return (f"the verifier never judged anything: {named} is not a verdict "
            f"(verdicts are {list(GRADED)})"
            + (f": {detail}" if detail else ""))


def artifact_infra_reason(what: str, path, before: dict, after: dict,
                          *, required: bool = True) -> str | None:
    """Why this artifact cannot be graded, or `None` when this invocation wrote it."""
    if before != after:
        return None
    if not after.get("exists"):
        if not required:
            return None
        return (f"no {what} at {path}: the run wrote nothing to grade, so the row is "
                "not a verdict")
    return (f"the {what} at {path} was not written by this run "
            f"(mtime {after['mtimeNs']}, sha256 {str(after['sha256'])[:12]} unchanged): "
            "it belongs to an earlier invocation, and grading it would read a relic as "
            "this run's verdict")
