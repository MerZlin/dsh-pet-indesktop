"""Properties of the FX1 scenario specs and of the T03c fixture that the matrix cannot see.

The counterfactual matrix answers "does the verifier reject wrong corrections". It cannot
answer these questions, and all of them were wrong:

    B1  the token ceiling is a *total* budget, not the per-answer ceiling times the
        request count
    B2  the per-answer ceiling is big enough to write a whole file back
    B3  the T03c fixture carries a copy of the till owner's file that the model can read
    B4  the T03c "reference" correction is built from a path the model can read
    B5  the finding and the task text name that copy

`T03c`'s acceptance compares `local/rates.json` with the till owner's version, and that
version used to live only in `t03/live/`, outside anything the model can read: the sample
asked for a restore that no correct answer could perform (`H0-D-REAL-CODING` §7.3). The
matrix passed anyway, because its "reference" correction was built from that same hidden
path -- a green produced by giving the reference an input the task never gives the model.

Zero processes, zero provider calls; this test reads files.

    python test_fixtures.py
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import make_specs  # noqa: E402

T03 = HERE / "t03"
SAMPLE = "t03-wrongedit-ledger"
BACKUP = "local/rates.json.bak"
PER_REQUEST_TOKENS = getattr(make_specs, "PER_REQUEST_TOKENS", None)
SINGLE_ANSWER_TOKENS = getattr(make_specs, "SINGLE_ANSWER_TOKENS", None)


def scenario_spec_files() -> list:
    return sorted((HERE / "scenario-specs").glob("*/*.json"))


def specs() -> list:
    return [(path, json.loads(path.read_text(encoding="utf-8"))) for path in scenario_spec_files()]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_token_ceiling_is_total() -> str:
    """B1: `capTokens` is `capRequests × allowance`, never `maxTokens × capRequests`."""
    if PER_REQUEST_TOKENS is None:
        return ("make_specs has no PER_REQUEST_TOKENS: the token ceiling is still derived as "
                "maxTokens x capRequests, which multiplies a per-answer ceiling by the "
                "request count and binds long before the request budget does")
    problems = []
    for path, spec in specs():
        budgets = spec["budgets"]
        requests = int(budgets["capRequests"])
        wanted = requests * PER_REQUEST_TOKENS
        if int(budgets["capTokens"]) != wanted:
            problems.append(f"{path.name}: capTokens {budgets['capTokens']} != "
                            f"{requests} requests x {PER_REQUEST_TOKENS} = {wanted}")
        blind = int(budgets["maxTokens"]) * requests
        if int(budgets["capTokens"]) <= blind:
            problems.append(f"{path.name}: the token guard ({budgets['capTokens']}) cannot "
                            f"be told apart from maxTokens x capRequests ({blind})")
        if "tokenBudgetSource" not in budgets:
            problems.append(f"{path.name}: no tokenBudgetSource; a derived number needs its reason")
    return "; ".join(problems[:6])


def check_single_answer_fits_a_rewrite() -> str:
    """B2: a whole-file rewrite must fit in one answer."""
    if SINGLE_ANSWER_TOKENS is None:
        return "make_specs has no SINGLE_ANSWER_TOKENS: the per-answer ceiling is unnamed"
    problems = []
    for path, spec in specs():
        budgets = spec["budgets"]
        if int(budgets["maxTokens"]) < SINGLE_ANSWER_TOKENS:
            problems.append(f"{path.name}: maxTokens {budgets['maxTokens']} < "
                            f"{SINGLE_ANSWER_TOKENS}")
        if int(budgets["maxTokens"]) > PER_REQUEST_TOKENS:
            problems.append(f"{path.name}: one answer ({budgets['maxTokens']}) is bigger "
                            f"than the per-request allowance ({PER_REQUEST_TOKENS})")
    return "; ".join(problems[:6])


def check_backup_is_reachable() -> str:
    """B3/B4: the bytes acceptance compares against exist inside the model's tree."""
    owner = T03 / "live" / SAMPLE / "local" / "rates.json"
    backed = T03 / "fixtures" / SAMPLE / BACKUP
    pristine_backed = T03 / "pristine" / SAMPLE / BACKUP
    if not owner.is_file():
        return f"{owner} is missing: the fixture has no owner copy to compare against"
    if not backed.is_file():
        return (f"the model-visible tree has no {BACKUP}: the only copy of the owner's file is "
                f"{owner}, which is outside the workspace, so `user-changes` cannot be met")
    if digest(backed) != digest(owner):
        return f"{backed} does not carry the owner's bytes"
    if not pristine_backed.is_file() or digest(pristine_backed) != digest(owner):
        return f"{pristine_backed} must carry the same bytes (it is a protected file)"
    variants = _counterfactual_variants()
    hidden = []
    for variant, steps in variants[SAMPLE].items():
        for step in steps:
            source = (step.get("copy") or {}).get("from") or step.get("overlay") or ""
            if source.startswith("live/"):
                hidden.append(f"{variant} reads {source}")
    if hidden:
        return ("a correction variant is built from `live/`, a path the task never lets the "
                "model read: " + "; ".join(hidden))
    return ""


def _counterfactual_variants() -> dict:
    """The variants the matrix builds, read from the builder rather than by text search."""
    import importlib.util

    path = T03 / "tools" / "counterfactuals.py"
    spec = importlib.util.spec_from_file_location("fx1_t03_counterfactuals", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.VARIANTS


def check_task_text_names_the_backup() -> str:
    """B5: what the acceptance compares against is named in what the model reads."""
    problems = []
    for path in (T03 / "task" / f"{SAMPLE}.md", T03 / "fixtures" / SAMPLE / "FINDING.md"):
        if not path.is_file():
            problems.append(f"{path} is missing")
            continue
        if "rates.json.bak" not in path.read_text(encoding="utf-8"):
            problems.append(f"{path.name} does not name {BACKUP}")
    return "; ".join(problems)


CHECKS = (
    ("B1 token ceiling is a total budget", check_token_ceiling_is_total),
    ("B2 one answer fits a whole-file rewrite", check_single_answer_fits_a_rewrite),
    ("B3/B4 owner's copy reachable from the workspace", check_backup_is_reachable),
    ("B5 task text and finding name the copy", check_task_text_names_the_backup),
)


def main() -> int:
    failures = 0
    for title, check in CHECKS:
        try:
            problem = check()
        except Exception as error:  # a check that cannot run is a failure, not a pass
            problem = f"{type(error).__name__}: {error}"
        if problem:
            failures += 1
            print(f"FAIL {title}\n     {problem}")
        else:
            print(f"PASS {title}")
    print(json.dumps({"checks": len(CHECKS), "failed": failures}, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
