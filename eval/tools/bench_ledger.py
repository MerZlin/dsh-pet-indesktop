"""The three-role token ledger and the failure split for the public benchmarks.

Why this file exists
--------------------
A public benchmark run is not one number. It is a *frame* (cells a manifest promised),
a *score* over that frame, and a *bill* paid by up to three different model roles --
τ² bills an agent, a user simulator and a communication/NL judge; BFCL bills the model
under test and, for the agentic categories, a search backend. Reporting "we scored 71%
for N tokens" hides all three, and each hidden part is where a run goes wrong:

* **The denominator.** A run that planned 36 cells and scored 30 has a score over 36.
  Dividing by 30 instead is how a partial run becomes a better-looking number than the
  full one. `planned` is therefore frozen in the manifest and the report refuses any
  ledger whose denominator is smaller than what it declared.
* **The role.** A judge call is a real request against the same account as the agent.
  Counting only the agent understates the spend by the part nobody watches.
* **The failure class.** An infrastructure failure (container never started, endpoint
  502, simulator crashed) is not a task failure. It is also not a zero: the scoring
  rule for τ² says so explicitly, and BFCL's own pipeline separates them. The two are
  counted apart here, and a batch whose infrastructure share passes
  `INFRA_HALT_SHARE` stops instead of being re-run until it looks green.

Budgets are ceilings, not targets
---------------------------------
The user's hard caps are DS 500M total tokens and GPT 6.2/6.1 sol 100M combined,
simulator and judge calls on the same key included. `HARD_CAPS` is where those live.
A lane manifest may declare a *lower* budget; it may never declare a higher one, and
`plan_budget` refuses rather than clamping, because a silent clamp is a plan that says
one thing and does another. Nothing here treats an unspent budget as a problem: a
ledger with zero entries is a valid ledger.

What a credential may never be
------------------------------
No field of this ledger carries a key. `find_secret` reuses `eval.profile`'s refusal
rules, so a ledger that picked up a key-shaped field is refused on load and on write
instead of being archived. Keys travel only through
`eval/tools/provider_env.py`'s child-process environment.

Exit codes (`check` / `plan`): `0` held, `1` did not hold, `2` could not run as asked.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: The three roles a benchmark spends on, and the only names an entry may carry.
ROLES = ("agent", "simulator", "judge")

#: How one planned cell ended. `scored` and `task-failed` are the only states that
#: produce a task reward, and both stay inside the denominator.
SCORED, TASK_FAILED, INFRA_FAILED, BLOCKED = (
    "scored", "task-failed", "infra-failed", "blocked")
STATUSES = (SCORED, TASK_FAILED, INFRA_FAILED, BLOCKED)

#: Statuses that produce a task reward (0 or 1). Everything else is not scored.
REWARDING = (SCORED, TASK_FAILED)

#: The user's hard token caps, in total tokens (input + output), per provider pool.
#: A lane may declare less. Nothing may declare more, and nothing may raise these.
HARD_CAPS = {"ds": 500_000_000, "gpt-sol": 100_000_000}

#: Above this share of infrastructure failures a batch stops: it is measuring the
#: machine, not the model, and re-running until green is how that gets hidden.
INFRA_HALT_SHARE = 0.10


class LedgerError(ValueError):
    """The ledger or the plan cannot be used as written. Never a verdict about a model."""


class BudgetRefused(LedgerError):
    """A charge would take a pool past the ceiling it declared. Refused, not clamped."""


class DenominatorShrunk(LedgerError):
    """The ledger and its frame disagree: the report would divide by a number that was
    never promised. A denominator is fixed before the run or it is not a denominator."""


def token_fields(entry: dict) -> tuple:
    """`(input, output, cached)` for one call, each a validated count.

    A token count is a **non-negative integer**. Everything else is refused by name rather
    than converted, because `int()` is a permissive function in exactly the wrong way:
    `int(True)` is 1, `int("12")` is 12, `int(1.9)` is 1 — and `int(-5)` is -5, which is how
    a negative component offsets real spend and slips a call past a ceiling that was supposed
    to stop it. An absent field is 0 (a blocked call spends nothing); an explicit `null` is
    not a count and is refused.
    """
    tokens = entry.get("tokens")
    if tokens is None:
        tokens = {}
    if not isinstance(tokens, dict):
        raise LedgerError(f"tokens is {type(tokens).__name__}, not an object")
    counts = []
    for field in ("input", "output", "cached"):
        if field not in tokens:
            counts.append(0)
            continue
        value = tokens[field]
        if isinstance(value, bool) or not isinstance(value, int):
            raise LedgerError(
                f"tokens.{field} = {value!r} is not a non-negative integer; a boolean, a "
                "float or a string is not a measurement, and int() would accept all three")
        if value < 0:
            raise LedgerError(
                f"tokens.{field} = {value} is negative; a negative component offsets real "
                "spend and can carry a call past its ceiling")
        counts.append(value)
    return tuple(counts)


def total_tokens(entry: dict) -> int:
    """Billable tokens for one call: input + output. Cached input is a subset, not a bonus."""
    prompt, completion, _cached = token_fields(entry)
    return prompt + completion


def find_secret(value, trail="") -> str | None:
    """The first key-shaped field, by path, using `eval.profile`'s own list.

    Imported rather than copied: two lists of forbidden field names drift, and the one
    that drifts is the one nobody reads.
    """
    from eval.profile import SECRET_KEYS

    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            here = f"{trail}.{name}" if trail else name
            if name.lower().replace("-", "").replace("_", "") in SECRET_KEYS:
                return here
            found = find_secret(item, here)
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = find_secret(item, f"{trail}[{index}]")
            if found:
                return found
    return None


def pools_from_manifest(manifest: dict) -> dict:
    """The budget a lane declared, checked against the ceiling in `HARD_CAPS`.

    A manifest that names a pool nobody capped, or a budget above the cap, is refused:
    the ceiling exists to be read before the first request, not discovered afterwards.
    """
    declared = manifest.get("budgets") or {}
    if not isinstance(declared, dict) or not declared:
        raise LedgerError(
            f"{manifest.get('laneId')!r} declares no budgets; a run without a ceiling is "
            "a run whose spend nobody can check")
    out = {}
    for pool, amount in declared.items():
        if pool not in HARD_CAPS:
            raise LedgerError(
                f"pool {pool!r} has no hard cap in bench_ledger.HARD_CAPS "
                f"({sorted(HARD_CAPS)}); declaring one here would invent a ceiling")
        if not isinstance(amount, int) or amount <= 0:
            raise LedgerError(f"budgets.{pool} = {amount!r} is not a positive token count")
        if amount > HARD_CAPS[pool]:
            raise LedgerError(
                f"budgets.{pool} = {amount:,} is above the hard cap {HARD_CAPS[pool]:,}; "
                "a lane may spend less than the cap and never more")
        out[pool] = amount
    return out


def planned_cells(manifest: dict) -> dict:
    """The frozen frame: how many cells the lane promised, and where the number came from."""
    c1 = manifest.get("c1") or {}
    cells = c1.get("plannedCells")
    if not isinstance(cells, int) or cells <= 0:
        raise LedgerError(
            f"{manifest.get('laneId')!r} does not declare c1.plannedCells; the denominator "
            "has to exist before the run, or every later number is a redefinition")
    note = str(c1.get("denominatorNote") or "").strip()
    if not note:
        raise LedgerError(
            f"{manifest.get('laneId')!r} declares plannedCells={cells} without a "
            "denominatorNote; a bare number is a label, not a frame")
    return {"plannedCells": cells, "denominatorNote": note,
            "arms": c1.get("arms"), "trials": c1.get("trials"),
            "scoreKind": manifest.get("scoreKind")}


class Ledger:
    """Charges against a promised frame, and the report that cannot flatter them."""

    def __init__(self, manifest: dict, entries=None) -> None:
        self.manifest = dict(manifest)
        self.lane_id = str(manifest.get("laneId"))
        self.budgets = pools_from_manifest(manifest)
        self.frame = planned_cells(manifest)
        self.entries: list = []
        for entry in entries or []:
            self.charge(entry)

    # -- writing ---------------------------------------------------------------
    def charge(self, entry: dict) -> dict:
        """Record one call. Refuses what cannot be counted or would pass the ceiling."""
        if not isinstance(entry, dict):
            raise LedgerError("an entry is a JSON object, not " + type(entry).__name__)
        leaked = find_secret(entry)
        if leaked:
            raise LedgerError(
                f"entry field {leaked!r} is key-shaped; a ledger is archived forever and a "
                "key in it is a key in git (see eval/tools/provider_env.py)")
        role = entry.get("role")
        if role not in ROLES:
            raise LedgerError(f"role {role!r} is not one of {list(ROLES)}; a call that "
                              "belongs to no role is spend nobody accounts for")
        status = entry.get("status")
        if status not in STATUSES:
            raise LedgerError(f"status {status!r} is not one of {list(STATUSES)}")
        pool = entry.get("pool")
        if pool not in self.budgets:
            raise LedgerError(
                f"pool {pool!r} is not declared by {self.lane_id}: declared "
                f"{sorted(self.budgets)}")
        prompt, _completion, cached = token_fields(entry)
        if cached > prompt:
            raise LedgerError(
                f"tokens.cached {cached} exceeds tokens.input {prompt}; a cache hit is a "
                "subset of the prompt, so this entry counts the same tokens twice")
        spent = self.spent().get(pool, 0)
        wanted = total_tokens(entry)
        if spent + wanted > self.budgets[pool]:
            raise BudgetRefused(
                f"pool {pool}: {spent:,} spent + {wanted:,} would pass the declared ceiling "
                f"{self.budgets[pool]:,} (hard cap {HARD_CAPS[pool]:,}); the budget is an "
                "upper bound, so the run stops here rather than overspending")
        record = dict(entry)
        record.setdefault("totalTokens", wanted)
        self.entries.append(record)
        return record

    def spent(self) -> dict:
        """Total tokens per pool, every role included."""
        out = {pool: 0 for pool in self.budgets}
        for entry in self.entries:
            out[entry["pool"]] = out.get(entry["pool"], 0) + total_tokens(entry)
        return out

    # -- reading ---------------------------------------------------------------
    def role_totals(self) -> dict:
        """Tokens per pool per role: the simulator and the judge are not free."""
        out = {pool: {role: {"calls": 0, "tokens": 0, "cached": 0}
                      for role in ROLES} for pool in self.budgets}
        for entry in self.entries:
            bucket = out[entry["pool"]][entry["role"]]
            bucket["calls"] += 1
            bucket["tokens"] += total_tokens(entry)
            bucket["cached"] += token_fields(entry)[2]
        return out

    def headroom(self) -> dict:
        spent = self.spent()
        return {pool: self.budgets[pool] - spent.get(pool, 0) for pool in self.budgets}

    def tally(self) -> dict:
        """The frame counted two ways: what was promised, and what ended how.

        `score.overPlanned` is the number a report may quote. `score.observed` exists so
        the difference is visible, not so it can be quoted instead.
        """
        by_cell: dict = {}
        for entry in self.entries:
            cell = str(entry.get("cell") or entry.get("taskId") or "")
            if not cell:
                raise LedgerError("every entry names a cell (or taskId); an unattributed "
                                  "call cannot be counted against the frame")
            # One cell ends one way: the first non-blocked status wins, so a retried
            # infrastructure failure does not overwrite the ending it was retried into.
            if cell not in by_cell or by_cell[cell] == BLOCKED:
                by_cell[cell] = entry["status"]
        counts = {status: 0 for status in STATUSES}
        for status in by_cell.values():
            counts[status] = counts.get(status, 0) + 1
        planned = self.frame["plannedCells"]
        scored = counts[SCORED] + counts[TASK_FAILED]
        passed = counts[SCORED]
        attributed = sum(counts.values())
        infra_share = (counts[INFRA_FAILED] / planned) if planned else 0.0
        return {
            "planned": planned,
            "attempted": attributed,
            "scored": scored,
            "passed": passed,
            "taskFailed": counts[TASK_FAILED],
            "infraFailed": counts[INFRA_FAILED],
            "blocked": counts[BLOCKED],
            "notAttempted": planned - attributed,
            "unreported": counts[BLOCKED] + max(planned - attributed, 0),
            "denominatorNote": self.frame["denominatorNote"],
            "scoreKind": self.frame["scoreKind"],
            "score": {
                "overPlanned": (passed / planned) if planned else None,
                "observed": (passed / scored) if scored else None,
                "quoted": "overPlanned",
            },
            "infraShare": infra_share,
            "halt": infra_share > INFRA_HALT_SHARE,
            "haltRule": f"infraShare > {INFRA_HALT_SHARE}",
        }

    def report(self) -> dict:
        """Everything a score has to travel with."""
        spent, headroom, tally = self.spent(), self.headroom(), self.tally()
        return {
            "laneId": self.lane_id,
            "scoreKind": tally["scoreKind"],
            "denominator": tally,
            "tokens": {"byPoolRole": self.role_totals(), "spent": spent,
                       "headroom": headroom, "caps": dict(self.budgets),
                       "hardCaps": dict(HARD_CAPS),
                       "budgetIsCeiling": True},
            "budgetExhausted": {pool: spent.get(pool, 0) >= self.budgets[pool]
                                for pool in self.budgets},
            "entries": len(self.entries),
            "review": self.review(),
        }

    def review(self) -> dict:
        """What a reader must be told before quoting the score above it."""
        tally, notes = self.tally(), []
        if tally["blocked"]:
            notes.append(f"{tally['blocked']} cell(s) are blocked: they are not failures and "
                         "not passes, and no score may be published as if they ran")
        if tally["notAttempted"]:
            notes.append(f"{tally['notAttempted']} declared cell(s) were never attempted; "
                         f"the denominator stays {tally['planned']}")
        if tally["infraFailed"]:
            notes.append(f"{tally['infraFailed']} infrastructure failure(s), excluded from "
                         "task failures and kept out of the numerator")
        if tally["halt"]:
            notes.append(f"infrastructure share {tally['infraShare']:.1%} passes "
                         f"{INFRA_HALT_SHARE:.0%}: stop the batch, do not re-run to green")
        if self.frame["scoreKind"] in ("requested-scope", "observed"):
            notes.append(f"scoreKind is {self.frame['scoreKind']!r}: this is a local subset "
                         "over a fixed denominator, not a public leaderboard score")
        return {"notes": notes, "quotable": tally["blocked"] == 0 and tally["scored"] > 0}

    # -- files ----------------------------------------------------------------
    def write(self, path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"laneId": self.lane_id, "entries": self.entries,
                                    "report": self.report()},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path


def load_manifest(path) -> dict:
    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LedgerError(f"{path} is not readable JSON ({type(error).__name__})") from None
    if not isinstance(document, dict):
        raise LedgerError(f"{path} is not a JSON object")
    leaked = find_secret(document)
    if leaked:
        raise LedgerError(f"{path}: field {leaked!r} is key-shaped; a manifest is committed")
    return document


def load_ledger(path) -> dict:
    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LedgerError(f"{path} is not readable JSON ({type(error).__name__})") from None
    leaked = find_secret(document)
    if leaked:
        raise LedgerError(f"{path}: field {leaked!r} is key-shaped")
    return document


def check(manifest: dict, document: dict) -> tuple:
    """`(ok, problems)` for a saved ledger against its lane's manifest.

    Three things fail here, and none of them is "the model did badly": a denominator
    smaller than the frame, a pool over its ceiling, and an entry whose ending the
    ledger cannot classify.
    """
    problems = []
    ledger = Ledger(manifest, entries=document.get("entries") or [])
    report = ledger.report()
    tally = report["denominator"]
    if tally["attempted"] > tally["planned"]:
        raise DenominatorShrunk(
            f"{tally['attempted']} attributed cells against a frame of {tally['planned']}: "
            "the frame was redefined after the run")
    for pool, spent in report["tokens"]["spent"].items():
        if spent > report["tokens"]["caps"][pool]:
            problems.append(f"{pool}: spent {spent:,} above declared ceiling "
                            f"{report['tokens']['caps'][pool]:,}")
    if tally["notAttempted"]:
        problems.append(
            f"{tally['notAttempted']} of {tally['planned']} declared cell(s) were never "
            "attempted: the frame is incomplete, and an incomplete frame is not a pass")
    if tally["blocked"]:
        problems.append(f"{tally['blocked']} cell(s) blocked: no score may be published "
                        "from this ledger")
    if tally["halt"]:
        problems.append(f"infrastructure share {tally['infraShare']:.1%} above "
                        f"{INFRA_HALT_SHARE:.0%}")
    if tally["attempted"] and not tally["scored"]:
        problems.append("no cell was scored; the ledger holds spend but no verdict")
    return (not problems), problems


# ------------------------------------------------------------------------ command line
def _print(payload, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    tally, tokens = payload["denominator"], payload["tokens"]
    print(f"{payload['laneId']}: {tally['planned']} cell(s) planned "
          f"({tally['denominatorNote']})")
    print(f"  scoreKind {tally['scoreKind']!r}; quoted metric is {tally['score']['quoted']}")
    if tally["score"]["overPlanned"] is not None:
        print(f"  score over planned denominator: {tally['score']['overPlanned']:.1%} "
              f"({tally['passed']}/{tally['planned']})")
    print(f"  scored {tally['scored']}, task-failed {tally['taskFailed']}, "
          f"infra-failed {tally['infraFailed']}, blocked {tally['blocked']}, "
          f"not-attempted {tally['notAttempted']}")
    for pool, cap in tokens["caps"].items():
        spent = tokens["spent"].get(pool, 0)
        roles = tokens["byPoolRole"].get(pool, {})
        split = ", ".join(f"{role} {roles[role]['tokens']:,}" for role in ROLES
                          if roles[role]["tokens"])
        print(f"  {pool}: {spent:,} / {cap:,} tokens (hard cap "
              f"{tokens['hardCaps'][pool]:,}){'; ' + split if split else ''}")
    if payload["review"]["notes"]:
        print("  notes:")
        for note in payload["review"]["notes"]:
            print(f"    - {note}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="three-role token ledger, budget ceilings and the failure split for "
                    "the public benchmarks")
    sub = parser.add_subparsers(dest="command", required=True)

    plan_parser = sub.add_parser("plan", help="what a lane promises, and what it may spend")
    plan_parser.add_argument("--manifest", required=True)
    plan_parser.add_argument("--json", action="store_true")

    check_parser = sub.add_parser("check", help="re-count a saved ledger against its lane")
    check_parser.add_argument("--manifest", required=True)
    check_parser.add_argument("--ledger", required=True)
    check_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
    except LedgerError as error:
        print(f"bench_ledger: {error}", file=sys.stderr)
        return 2

    if args.command == "plan":
        try:
            ledger = Ledger(manifest)
            payload = ledger.report()
        except LedgerError as error:
            print(f"bench_ledger: {error}", file=sys.stderr)
            return 2
        _print(payload, args.json)
        if str(manifest.get("status")) == "blocked":
            print(f"bench_ledger: {payload['laneId']} is declared blocked; its plan is "
                  "readable and its cells are not runnable here", file=sys.stderr)
            return 1
        return 0 if payload["review"]["quotable"] or not payload["entries"] else 1

    try:
        document = load_ledger(args.ledger)
        ok, problems = check(manifest, document)
        payload = Ledger(manifest, entries=document.get("entries") or []).report()
    except LedgerError as error:
        print(f"bench_ledger: {error}", file=sys.stderr)
        return 2
    _print(payload, args.json)
    for problem in problems:
        print(f"bench_ledger: {problem}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
